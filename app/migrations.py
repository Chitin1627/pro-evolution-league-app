import logging
from datetime import datetime, timezone
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models import Match, MatchStat, Preference, Season, SeasonPlayer, SystemSetting, Team, User

logger = logging.getLogger(__name__)


def _ensure_initial_season_row(engine: Engine) -> int:
    """Ensure at least one Season row exists (Season 1, active) and return active season id."""
    is_pg = engine.dialect.name == "postgresql"
    now = datetime.now(timezone.utc)

    with engine.begin() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM seasons")).scalar() or 0
        if count == 0:
            if is_pg:
                conn.execute(
                    text(
                        """
                        INSERT INTO seasons (id, season_number, name, is_active, started_at)
                        VALUES (1, 1, 'Season 1', TRUE, :now)
                        """
                    ),
                    {"now": now},
                )
                conn.execute(
                    text(
                        """
                        SELECT setval(
                            pg_get_serial_sequence('seasons', 'id'),
                            COALESCE((SELECT MAX(id) FROM seasons), 1),
                            true
                        )
                        """
                    )
                )
            else:
                conn.execute(
                    text(
                        """
                        INSERT INTO seasons (id, season_number, name, is_active, started_at)
                        VALUES (1, 1, 'Season 1', 1, :now)
                        """
                    ),
                    {"now": now.isoformat()},
                )
            return 1

        active_row = conn.execute(
            text("SELECT id FROM seasons WHERE is_active = :active ORDER BY season_number DESC LIMIT 1"),
            {"active": True if is_pg else 1},
        ).fetchone()
        if active_row:
            return int(active_row[0])

        latest_row = conn.execute(
            text("SELECT id FROM seasons ORDER BY season_number DESC LIMIT 1")
        ).fetchone()
        latest_id = int(latest_row[0])
        conn.execute(
            text("UPDATE seasons SET is_active = :active WHERE id = :sid"),
            {"active": True if is_pg else 1, "sid": latest_id},
        )
        return latest_id


def _migrate_postgresql(engine: Engine, default_season_id: int) -> None:
    """Idempotently add season_id columns and per-season unique constraints on PostgreSQL."""
    inspector = inspect(engine)
    season_tables = ("preferences", "teams", "matches", "match_stats")

    with engine.begin() as conn:
        for tbl in season_tables:
            cols = {c["name"] for c in inspector.get_columns(tbl)}
            if "season_id" not in cols:
                logger.info("Migrating PostgreSQL table '%s': adding season_id column", tbl)
                conn.execute(
                    text(
                        f"ALTER TABLE {tbl} "
                        f"ADD COLUMN season_id INTEGER NOT NULL DEFAULT {int(default_season_id)} "
                        f"REFERENCES seasons(id) ON DELETE CASCADE"
                    )
                )
                conn.execute(text(f"ALTER TABLE {tbl} ALTER COLUMN season_id DROP DEFAULT"))
                conn.execute(
                    text(f"CREATE INDEX IF NOT EXISTS ix_{tbl}_season_id ON {tbl} (season_id)")
                )

        # Update unique constraints on teams & preferences to include season_id
        for tbl, desired_constraints in (
            (
                "teams",
                (
                    ("uq_season_team_name", "(season_id, name)"),
                    ("uq_season_team_player1", "(season_id, player1_id)"),
                    ("uq_season_team_player2", "(season_id, player2_id)"),
                ),
            ),
            (
                "preferences",
                (
                    ("uq_season_user_ranked_target", "(season_id, user_id, ranked_user_id)"),
                    ("uq_season_user_rank_position", "(season_id, user_id, rank_value)"),
                ),
            ),
        ):
            # Drop any legacy unique constraint on this table that does not include season_id
            legacy_constraints = conn.execute(
                text(
                    """
                    SELECT c.conname
                    FROM pg_constraint c
                    JOIN pg_class t ON c.conrelid = t.oid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'public'
                      AND t.relname = :tbl
                      AND c.contype = 'u'
                      AND NOT EXISTS (
                          SELECT 1
                          FROM unnest(c.conkey) AS k(attnum)
                          JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
                          WHERE a.attname = 'season_id'
                      )
                    """
                ),
                {"tbl": tbl},
            ).fetchall()
            for (conname,) in legacy_constraints:
                logger.info("Dropping legacy unique constraint '%s' on '%s'", conname, tbl)
                conn.execute(text(f'ALTER TABLE {tbl} DROP CONSTRAINT IF EXISTS "{conname}"'))

            # Ensure all desired per-season unique constraints exist
            existing_names = {
                r[0]
                for r in conn.execute(
                    text(
                        """
                        SELECT c.conname
                        FROM pg_constraint c
                        JOIN pg_class t ON c.conrelid = t.oid
                        JOIN pg_namespace n ON n.oid = t.relnamespace
                        WHERE n.nspname = 'public'
                          AND t.relname = :tbl
                          AND c.contype = 'u'
                        """
                    ),
                    {"tbl": tbl},
                ).fetchall()
            }
            for conname, cols_sql in desired_constraints:
                if conname not in existing_names:
                    logger.info("Adding unique constraint '%s' on '%s'", conname, tbl)
                    conn.execute(
                        text(f'ALTER TABLE {tbl} ADD CONSTRAINT "{conname}" UNIQUE {cols_sql}')
                    )

        # Ensure seasons id sequence is ahead of MAX(id)
        conn.execute(
            text(
                """
                SELECT setval(
                    pg_get_serial_sequence('seasons', 'id'),
                    COALESCE((SELECT MAX(id) FROM seasons), 1),
                    true
                )
                """
            )
        )


def _sqlite_table_needs_rebuild(engine: Engine, table_name: str) -> bool:
    inspector = inspect(engine)
    cols = {c["name"] for c in inspector.get_columns(table_name)}
    if "season_id" not in cols:
        return True
    if table_name in ("teams", "preferences"):
        uqs = inspector.get_unique_constraints(table_name)
        for uq in uqs:
            if "season_id" not in (uq.get("column_names") or []):
                return True
        # Also inspect unique indexes created by inline `unique=True`
        for idx in inspector.get_indexes(table_name):
            if idx.get("unique") and "season_id" not in (idx.get("column_names") or []):
                return True
    return False


def _migrate_sqlite(engine: Engine, default_season_id: int) -> None:
    """
    Idempotently rebuild legacy SQLite tables to add `season_id` and per-season
    unique constraints while preserving all existing rows.
    """
    specs = (
        (
            "preferences",
            Preference.__table__,
            ("id", "user_id", "ranked_user_id", "rank_value"),
        ),
        (
            "teams",
            Team.__table__,
            ("id", "name", "leader_id", "player1_id", "player2_id"),
        ),
        (
            "matches",
            Match.__table__,
            (
                "id",
                "matchweek",
                "home_team_id",
                "away_team_id",
                "home_score",
                "away_score",
                "status",
                "deadline",
                "submitted_at",
                "verified_at",
            ),
        ),
        (
            "match_stats",
            MatchStat.__table__,
            ("id", "match_id", "user_id", "total_points", "goals", "assists"),
        ),
    )

    tables_to_rebuild = [
        spec for spec in specs if _sqlite_table_needs_rebuild(engine, spec[0])
    ]
    if not tables_to_rebuild:
        return

    logger.info(
        "Migrating SQLite tables for multi-season support: %s",
        [s[0] for s in tables_to_rebuild],
    )

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("BEGIN")
        try:
            for tbl_name, sa_table, copy_cols in tables_to_rebuild:
                old_cols = {c["name"] for c in inspect(conn).get_columns(tbl_name)}
                backup_name = f"_legacy_{tbl_name}"
                conn.execute(text(f"DROP TABLE IF EXISTS {backup_name}"))
                conn.execute(text(f"ALTER TABLE {tbl_name} RENAME TO {backup_name}"))

                # Drop explicit indexes that followed the renamed table so new indexes can be created cleanly
                old_indexes = conn.execute(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name = :tbl AND sql IS NOT NULL"
                    ),
                    {"tbl": backup_name},
                ).fetchall()
                for (idx_name,) in old_indexes:
                    conn.execute(text(f'DROP INDEX IF EXISTS "{idx_name}"'))

                sa_table.create(bind=conn)

                target_cols = ["season_id"] + list(copy_cols)
                if "season_id" in old_cols:
                    select_exprs = [
                        f"COALESCE(season_id, {int(default_season_id)})"
                    ] + list(copy_cols)
                else:
                    select_exprs = [str(int(default_season_id))] + list(copy_cols)

                cols_csv = ", ".join(target_cols)
                select_csv = ", ".join(select_exprs)
                conn.execute(
                    text(
                        f"INSERT INTO {tbl_name} ({cols_csv}) "
                        f"SELECT {select_csv} FROM {backup_name}"
                    )
                )
                conn.execute(text(f"DROP TABLE {backup_name}"))
            conn.exec_driver_sql("COMMIT")
        except Exception:
            conn.exec_driver_sql("ROLLBACK")
            raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def migrate_season_schema(engine: Engine) -> int:
    """
    Ensure the database schema supports multiple seasons cleanly across both
    PostgreSQL (NeonDB) and SQLite without losing any existing Season 1 data.
    Returns the active season ID.
    """
    active_season_id = _ensure_initial_season_row(engine)
    if engine.dialect.name == "postgresql":
        _migrate_postgresql(engine, active_season_id)
    elif engine.dialect.name == "sqlite":
        _migrate_sqlite(engine, active_season_id)
    return active_season_id


def backfill_season_players_and_settings(db: Session) -> Season:
    """
    Idempotently sync `current_season_id` in system_settings and backfill
    `season_players` once for existing non-admin users on upgrade.
    """
    active_season = (
        db.query(Season)
        .filter(Season.is_active == True)  # noqa: E712
        .order_by(Season.season_number.desc())
        .first()
    )
    if not active_season:
        active_season = (
            db.query(Season).order_by(Season.season_number.desc()).first()
        )
        if not active_season:
            active_season = Season(
                season_number=1,
                name="Season 1",
                is_active=True,
                started_at=datetime.now(timezone.utc),
            )
            db.add(active_season)
            db.flush()
        else:
            active_season.is_active = True

    # Sync system_settings['current_season_id']
    setting_row = (
        db.query(SystemSetting)
        .filter(SystemSetting.key == "current_season_id")
        .first()
    )
    if setting_row:
        setting_row.value = str(active_season.id)
    else:
        db.add(SystemSetting(key="current_season_id", value=str(active_season.id)))

    # One-time backfill of season_players for existing pre-migration players
    backfill_flag = (
        db.query(SystemSetting)
        .filter(SystemSetting.key == "season_players_backfilled")
        .first()
    )
    if not backfill_flag:
        existing_enrolled = {
            uid
            for (uid,) in db.query(SeasonPlayer.user_id)
            .filter(SeasonPlayer.season_id == active_season.id)
            .all()
        }
        non_admins = (
            db.query(User)
            .filter(User.is_admin == False)  # noqa: E712
            .all()
        )
        for u in non_admins:
            if u.id not in existing_enrolled:
                db.add(SeasonPlayer(season_id=active_season.id, user_id=u.id))
        db.add(SystemSetting(key="season_players_backfilled", value="true"))

    db.commit()
    db.refresh(active_season)
    return active_season
