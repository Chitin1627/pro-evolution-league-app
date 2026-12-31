import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import sys

os.environ["DATABASE_URL"] = "sqlite://"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import get_active_season, get_system_settings_model
from app.cache import clear_all_cache
from app.database import Base
from app.migrations import migrate_season_schema
from app.models import Match, MatchStat, MatchStatus, Preference, Season, SeasonPlayer, Team, User
from app.routers.admin import (
    admin_delete_user,
    admin_generate_season_fixtures,
    admin_list_disputed_matches,
    admin_list_users,
    admin_start_new_season,
    admin_trigger_matchmaking,
    admin_update_season_enrollment,
    admin_update_settings,
)
from app.routers.auth import register_user
from app.routers.matches import (
    get_my_current_matches,
    list_all_matches,
    submit_match_score,
    verify_match_score,
)
from app.routers.preferences import get_my_preferences, update_my_preferences
from app.routers.standings import (
    get_league_standings,
    get_player_mvp_leaderboard,
    list_seasons,
)
from app.routers.teams import list_teams, update_my_team
from app.schemas import (
    GenerateFixturesIn,
    MatchSubmitIn,
    MatchVerifyIn,
    PlayerStatIn,
    PreferenceItemIn,
    PreferenceListIn,
    SeasonEnrollmentUpdateIn,
    StartNewSeasonIn,
    SystemSettingsUpdateIn,
    TeamUpdateIn,
    UserCreate,
)
from app.seed import seed_initial_data


def _make_inmemory_db():
    clear_all_cache()
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    migrate_season_schema(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    seed_initial_data(db)
    return engine, db


def test_full_multi_season_lifecycle_and_isolation() -> None:
    _, db = _make_inmemory_db()
    admin = db.query(User).filter(User.is_admin == True).first()  # noqa: E712

    # 1. Register 6 players in Season 1 (auto-enrolled in Season 1)
    players = []
    for i in range(1, 7):
        res = register_user(
            UserCreate(
                name=f"Player {i}",
                efootball_username=f"player_{i}",
                password="password123",
            ),
            db=db,
        )
        players.append(db.query(User).filter(User.id == res.user.id).first())

    s1 = get_active_season(db)
    assert s1.season_number == 1
    assert s1.name == "Season 1"
    assert db.query(SeasonPlayer).filter(SeasonPlayer.season_id == s1.id).count() == 6

    # 2. Open Preferences & submit preferences for Season 1
    admin_update_settings(
        SystemSettingsUpdateIn(registration_open=False, preferences_open=True),
        _admin=admin,
        db=db,
    )
    for p in players:
        others = [o for o in players if o.id != p.id]
        update_my_preferences(
            PreferenceListIn(
                rankings=[
                    PreferenceItemIn(ranked_user_id=o.id, rank_value=idx)
                    for idx, o in enumerate(others, start=1)
                ]
            ),
            current_user=p,
            db=db,
        )
    assert db.query(Preference).filter(Preference.season_id == s1.id).count() == 6 * 5

    # 3. Run Matchmaking & customize a Team Name in Season 1
    mm_res = admin_trigger_matchmaking(_admin=admin, db=db)
    assert len(mm_res["teams"]) == 3
    s1_teams = db.query(Team).filter(Team.season_id == s1.id).all()
    assert len(s1_teams) == 3

    first_team_player = db.query(User).filter(User.id == s1_teams[0].player1_id).first()
    update_my_team(
        TeamUpdateIn(name="Invincibles FC", leader_id=first_team_player.id),
        current_user=first_team_player,
        db=db,
    )

    # 4. Generate Fixtures & play 1 official match in Season 1
    admin_update_settings(SystemSettingsUpdateIn(team_setup_open=False), _admin=admin, db=db)
    admin_generate_season_fixtures(
        GenerateFixturesIn(round_robin_multiplier=1, matches_per_week=1),
        _admin=admin,
        db=db,
    )
    s1_matches = list_all_matches(
        season_id=s1.id, matchweek=None, status_filter=None, _=admin, db=db
    )
    assert len(s1_matches) == 3  # 3 teams, single round robin = 3 matches
    assert all(m.season_id == s1.id for m in s1_matches)

    m1 = s1_matches[0]
    home_p1 = db.query(User).filter(User.id == m1.home_players[0].id).first()
    away_p1 = db.query(User).filter(User.id == m1.away_players[0].id).first()
    submit_match_score(
        m1.id,
        MatchSubmitIn(
            home_score=3,
            away_score=1,
            player_stats=[
                PlayerStatIn(user_id=m1.home_players[0].id, total_points=1850, goals=2, assists=1),
                PlayerStatIn(user_id=m1.home_players[1].id, total_points=1400, goals=1, assists=2),
                PlayerStatIn(user_id=m1.away_players[0].id, total_points=1100, goals=1, assists=0),
                PlayerStatIn(user_id=m1.away_players[1].id, total_points=900, goals=0, assists=1),
            ],
        ),
        current_user=home_p1,
        db=db,
    )
    verify_match_score(m1.id, MatchVerifyIn(action="accept"), current_user=away_p1, db=db)

    s1_standings_before = get_league_standings(season_id=s1.id, _=admin, db=db)
    s1_lb_before = get_player_mvp_leaderboard(season_id=s1.id, _=admin, db=db)
    assert s1_standings_before[0].points == 3
    assert s1_lb_before[0].total_points == 1850

    # 5. Admin starts Season 2 -> Season 1 archived, phases reset, 6 players auto-enrolled
    start_res = admin_start_new_season(
        StartNewSeasonIn(name="Season 2: Champions Cup", auto_enroll_existing_players=True),
        _admin=admin,
        db=db,
    )
    s2 = get_active_season(db)
    assert s2.id != s1.id
    assert s2.season_number == 2
    assert s2.name == "Season 2: Champions Cup"
    assert start_res["enrolled_players_count"] == 6

    db.refresh(s1)
    assert s1.is_active is False
    assert s1.ended_at is not None

    cfg = get_system_settings_model(db)
    assert cfg.current_season_id == s2.id
    assert cfg.current_season_number == 2
    assert cfg.current_season_name == "Season 2: Champions Cup"
    assert cfg.registration_open is True
    assert cfg.preferences_open is False
    assert cfg.team_setup_open is False
    assert cfg.season_live is False
    assert cfg.current_matchweek == 1

    # 6. Historical protection: cannot hard-delete a player with Season 1 history
    try:
        admin_delete_user(players[0].id, admin=admin, db=db)
        raise AssertionError("Expected 400 when deleting player with Season 1 history")
    except HTTPException as exc:
        assert exc.status_code == 400

    # 7. Exclude 2 players from Season 2 (leaving 4 enrolled players) without affecting Season 1!
    admin_update_season_enrollment(
        players[4].id, SeasonEnrollmentUpdateIn(enrolled=False), _admin=admin, db=db
    )
    admin_update_season_enrollment(
        players[5].id, SeasonEnrollmentUpdateIn(enrolled=False), _admin=admin, db=db
    )

    users_list = admin_list_users(_admin=admin, db=db)
    by_id = {u.id: u for u in users_list}
    assert by_id[players[0].id].enrolled_in_current_season is True
    assert by_id[players[0].id].has_past_season_history is True
    assert by_id[players[4].id].enrolled_in_current_season is False
    assert by_id[players[4].id].has_past_season_history is True

    # Excluded player sees empty preferences list and cannot save preferences
    admin_update_settings(
        SystemSettingsUpdateIn(registration_open=False, preferences_open=True),
        _admin=admin,
        db=db,
    )
    assert get_my_preferences(current_user=players[4], db=db) == []
    assert len(get_my_preferences(current_user=players[0], db=db)) == 3  # Only the other 3 enrolled players

    # 8. Matchmaking in Season 2 pairs ONLY the 4 enrolled players -> 2 teams, and preserves Season 1!
    mm_s2 = admin_trigger_matchmaking(_admin=admin, db=db)
    assert len(mm_s2["teams"]) == 2
    assert len(list_teams(season_id=s1.id, _=admin, db=db)) == 3  # Season 1 untouched!
    assert len(list_teams(season_id=s2.id, _=admin, db=db)) == 2

    # Can reuse the exact same team name ("Invincibles FC") in Season 2!
    s2_team0 = db.query(Team).filter(Team.season_id == s2.id).first()
    s2_p1 = db.query(User).filter(User.id == s2_team0.player1_id).first()
    renamed = update_my_team(
        TeamUpdateIn(name="Invincibles FC", leader_id=s2_p1.id),
        current_user=s2_p1,
        db=db,
    )
    assert renamed.name == "Invincibles FC"
    assert renamed.season_id == s2.id

    # 9. Generate Season 2 fixtures & play a match -> Season 1 remains 100% isolated
    admin_update_settings(SystemSettingsUpdateIn(team_setup_open=False), _admin=admin, db=db)
    admin_generate_season_fixtures(
        GenerateFixturesIn(round_robin_multiplier=1, matches_per_week=1),
        _admin=admin,
        db=db,
    )
    s2_matches = list_all_matches(
        season_id=s2.id, matchweek=None, status_filter=None, _=admin, db=db
    )
    assert len(s2_matches) == 1
    assert (
        len(
            list_all_matches(
                season_id=s1.id, matchweek=None, status_filter=None, _=admin, db=db
            )
        )
        == 3
    )

    # Cannot submit or verify an archived Season 1 match while Season 2 is active
    s1_pending = next(m for m in s1_matches if m.status == MatchStatus.PENDING)
    s1_home_p = db.query(User).filter(User.id == s1_pending.home_players[0].id).first()
    try:
        submit_match_score(
            s1_pending.id,
            MatchSubmitIn(home_score=1, away_score=0, player_stats=[]),
            current_user=s1_home_p,
            db=db,
        )
        raise AssertionError("Expected 403 when submitting archived Season 1 match")
    except HTTPException as exc:
        assert exc.status_code == 403

    # Verify Season 2 standings start clean at 0 points while Season 1 retains its 3-point leader
    s2_standings = get_league_standings(season_id=s2.id, _=admin, db=db)
    assert len(s2_standings) == 2
    assert all(r.played == 0 and r.points == 0 for r in s2_standings)

    s1_standings_after = get_league_standings(season_id=s1.id, _=admin, db=db)
    assert s1_standings_after == s1_standings_before

    s1_lb_after = get_player_mvp_leaderboard(season_id=s1.id, _=admin, db=db)
    assert s1_lb_after == s1_lb_before

    s2_lb = get_player_mvp_leaderboard(season_id=s2.id, _=admin, db=db)
    assert len(s2_lb) == 4  # Only the 4 enrolled players in Season 2
    assert all(r.total_points == 0 for r in s2_lb)

    # Verify `/api/seasons` returns newest first with accurate counts
    seasons = list_seasons(_=admin, db=db)
    assert [s.season_number for s in seasons] == [2, 1]
    assert seasons[0].is_active is True and seasons[0].team_count == 2 and seasons[0].match_count == 1
    assert seasons[1].is_active is False and seasons[1].team_count == 3 and seasons[1].match_count == 3

    # Verify my-current only returns Season 2 fixtures
    my_curr = get_my_current_matches(current_user=s2_p1, db=db)
    assert len(my_curr) == 1
    assert my_curr[0].season_id == s2.id

    # Verify disputes endpoint is scoped to active season
    assert admin_list_disputed_matches(season_id=None, _admin=admin, db=db) == []
    print("PASS: test_full_multi_season_lifecycle_and_isolation")


def test_legacy_sqlite_migration_preserves_existing_data() -> None:
    """Simulate upgrading an existing pre-season SQLite database to the multi-season schema."""
    clear_all_cache()
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "legacy.db"
        raw = sqlite3.connect(db_path)
        now = datetime.now(timezone.utc).isoformat()
        raw.executescript(
            f"""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                efootball_username VARCHAR(100) NOT NULL UNIQUE,
                hashed_password VARCHAR(255) NOT NULL,
                is_admin BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL
            );
            CREATE TABLE preferences (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                ranked_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                rank_value INTEGER NOT NULL,
                CONSTRAINT uq_user_ranked_target UNIQUE (user_id, ranked_user_id),
                CONSTRAINT uq_user_rank_position UNIQUE (user_id, rank_value)
            );
            CREATE TABLE teams (
                id INTEGER PRIMARY KEY,
                name VARCHAR(120) NOT NULL UNIQUE,
                leader_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                player1_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                player2_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY,
                matchweek INTEGER NOT NULL,
                home_team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                away_team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                home_score INTEGER,
                away_score INTEGER,
                status VARCHAR(10) NOT NULL,
                deadline DATETIME,
                submitted_at DATETIME,
                verified_at DATETIME
            );
            CREATE TABLE match_stats (
                id INTEGER PRIMARY KEY,
                match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                total_points INTEGER NOT NULL,
                goals INTEGER NOT NULL,
                assists INTEGER NOT NULL,
                CONSTRAINT uq_match_user_stat UNIQUE (match_id, user_id)
            );
            CREATE TABLE system_settings (
                key VARCHAR(100) PRIMARY KEY,
                value VARCHAR(255) NOT NULL
            );

            INSERT INTO users VALUES (1, 'Admin', 'admin_ef', 'hash', 1, '{now}');
            INSERT INTO users VALUES (2, 'Alice', 'alice_ef', 'hash', 0, '{now}');
            INSERT INTO users VALUES (3, 'Bob', 'bob_ef', 'hash', 0, '{now}');
            INSERT INTO users VALUES (4, 'Cara', 'cara_ef', 'hash', 0, '{now}');
            INSERT INTO users VALUES (5, 'Dan', 'dan_ef', 'hash', 0, '{now}');
            INSERT INTO preferences VALUES (1, 2, 3, 1);
            INSERT INTO teams VALUES (1, 'Alpha FC', 2, 2, 3);
            INSERT INTO teams VALUES (2, 'Beta FC', 4, 4, 5);
            INSERT INTO matches VALUES (1, 1, 1, 2, 2, 0, 'ACCEPTED', NULL, '{now}', '{now}');
            INSERT INTO match_stats VALUES (1, 1, 2, 1500, 2, 0);
            INSERT INTO system_settings VALUES ('season_live', 'true');
            """
        )
        raw.commit()
        raw.close()

        engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        db = None
        try:
            Base.metadata.create_all(bind=engine)
            active_sid = migrate_season_schema(engine)
            assert active_sid == 1
            # Verify migration is idempotent across restarts
            assert migrate_season_schema(engine) == 1

            Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
            db = Session()
            seed_initial_data(db)

            # Verify season_id column exists in all 4 tables and preserved all data under season 1
            insp = inspect(engine)
            for tbl in ("preferences", "teams", "matches", "match_stats"):
                cols = {c["name"] for c in insp.get_columns(tbl)}
                assert "season_id" in cols, f"Missing season_id on {tbl}"

            assert db.query(Team).filter(Team.season_id == 1).count() == 2
            assert db.query(Match).filter(Match.season_id == 1).count() == 1
            assert db.query(MatchStat).filter(MatchStat.season_id == 1).count() == 1
            assert db.query(Preference).filter(Preference.season_id == 1).count() == 1
            assert db.query(SeasonPlayer).filter(SeasonPlayer.season_id == 1).count() == 4

            # Verify we can now insert Season 2 with the exact same team name & player IDs!
            s2 = Season(season_number=2, name="Season 2", is_active=False)
            db.add(s2)
            db.flush()
            db.add(Team(season_id=s2.id, name="Alpha FC", leader_id=2, player1_id=2, player2_id=4))
            db.commit()
            assert db.query(Team).filter(Team.season_id == s2.id).count() == 1
        finally:
            if db is not None:
                db.close()
            engine.dispose()

    print("PASS: test_legacy_sqlite_migration_preserves_existing_data")


if __name__ == "__main__":
    test_full_multi_season_lifecycle_and_isolation()
    test_legacy_sqlite_migration_preserves_existing_data()
    print("ALL SEASON TESTS PASSED!")
