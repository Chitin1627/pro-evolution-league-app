"""CLI utility to inspect or clean per-feature Bot State NeonDB tables (e.g. after stateful --dry-run tests)."""

from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import argparse  # noqa: E402
import asyncio  # noqa: E402
from typing import Optional  # noqa: E402

import psycopg  # noqa: E402

from commentary_bot.config import Settings  # noqa: E402
from commentary_bot.db.state_store import FEATURE_TABLES, PostgresStateStore  # noqa: E402


async def _run(
    feature: str,
    list_rows: bool,
    dry_run_only: bool,
    delete_all: bool,
    season_key: Optional[str],
    limit: int,
) -> None:
    settings = Settings.from_env()
    if not settings.has_state_db:
        print("STATE_DATABASE_URL is not configured in .env — nothing to inspect or clean.")
        return

    if feature not in FEATURE_TABLES:
        raise ValueError(f"Unknown feature '{feature}'. Available tables: {list(FEATURE_TABLES)}")

    table = FEATURE_TABLES[feature]
    store = PostgresStateStore(settings.state_database_url)
    await store.ensure_schema()

    async with await psycopg.AsyncConnection.connect(
        conninfo=settings.state_database_url,
        connect_timeout=15,
    ) as conn:
        async with conn.cursor() as cur:
            if list_rows or (not dry_run_only and not delete_all):
                if season_key:
                    await cur.execute(
                        f"""
                        SELECT id, season_key, matchweek, delivery_mode, angle, format_style,
                               primary_targets, slander_names, writer_model, telegram_message_id, posted_at
                        FROM {table}
                        WHERE season_key = %s
                        ORDER BY posted_at DESC, id DESC
                        LIMIT %s
                        """,
                        (season_key, max(1, limit)),
                    )
                else:
                    await cur.execute(
                        f"""
                        SELECT id, season_key, matchweek, delivery_mode, angle, format_style,
                               primary_targets, slander_names, writer_model, telegram_message_id, posted_at
                        FROM {table}
                        ORDER BY posted_at DESC, id DESC
                        LIMIT %s
                        """,
                        (max(1, limit),),
                    )
                rows = await cur.fetchall()
                print(f"Table '{table}' — showing {len(rows)} most recent row(s):")
                for r in rows:
                    (
                        rid,
                        skey,
                        mw,
                        mode,
                        angle,
                        fmt,
                        prim,
                        slander,
                        model,
                        tg_id,
                        posted_at,
                    ) = r
                    print(
                        f"  #{rid} | mw={mw} | mode={mode} | angle={angle} | fmt={fmt} "
                        f"| primary={prim} | slander={slander} | model={model} | tg={tg_id} | at={posted_at}"
                    )
                if not dry_run_only and not delete_all:
                    return

            if dry_run_only:
                if season_key:
                    await cur.execute(
                        f"DELETE FROM {table} WHERE delivery_mode = 'dry_run' AND season_key = %s",
                        (season_key,),
                    )
                else:
                    await cur.execute(f"DELETE FROM {table} WHERE delivery_mode = 'dry_run'")
                deleted = cur.rowcount
                await conn.commit()
                print(f"Deleted {deleted} dry_run row(s) from '{table}'.")
            elif delete_all:
                if season_key:
                    await cur.execute(f"DELETE FROM {table} WHERE season_key = %s", (season_key,))
                else:
                    await cur.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY")
                deleted = cur.rowcount
                await conn.commit()
                if season_key:
                    print(f"Deleted {deleted} row(s) for season_key={season_key} from '{table}'.")
                else:
                    print(f"Truncated '{table}' (all rows removed and ID sequence reset).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect or clean Bot State NeonDB tables.")
    parser.add_argument("--feature", default="hater_central", help="Feature table to inspect/clean (default: hater_central)")
    parser.add_argument("--list", action="store_true", help="List recent rows in the feature table")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run-only", action="store_true", help="Delete only rows where delivery_mode = 'dry_run'")
    mode.add_argument("--all", action="store_true", help="Delete ALL rows from the feature table (TRUNCATE)")
    parser.add_argument("--season-key", default=None, help="Optionally restrict list/delete to a specific season_key")
    parser.add_argument("--limit", type=int, default=20, help="Max rows to print with --list (default: 20)")
    args = parser.parse_args()

    if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    asyncio.run(
        _run(
            feature=args.feature,
            list_rows=bool(args.list),
            dry_run_only=bool(args.dry_run_only),
            delete_all=bool(args.all),
            season_key=args.season_key,
            limit=args.limit,
        )
    )


if __name__ == "__main__":
    main()
