from pathlib import Path
import sys

# Ensure parent repo directory is on sys.path so FadeHost can start the bot
# either with Root Directory = `bot` (`python main.py`) or from repo root (`python -m bot.main`).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import asyncio  # noqa: E402
import logging  # noqa: E402

from telegram import BotCommand  # noqa: E402
from telegram.ext import (  # noqa: E402
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    CommandHandler,
)

from bot.api_client import LeagueApiClient  # noqa: E402
from bot.config import BotSettings  # noqa: E402
from bot.db import BotDatabase  # noqa: E402
from bot.handlers.callbacks import handle_callback_query  # noqa: E402
from bot.handlers.commands import (  # noqa: E402
    cmd_chatid,
    cmd_h2h,
    cmd_link,
    cmd_mvp,
    cmd_my,
    cmd_standings,
    cmd_topassists,
    cmd_topgoals,
    cmd_unlink,
)
from bot.jobs.reminders import (  # noqa: E402
    SYNC_JOB_NAME,
    execute_cutoff_with_fallback,
    has_unhandled_expired_cutoff,
    periodic_deadline_sync_job,
    publish_matchweek_recap_if_complete,
    publish_matchweek_scoreboard_if_needed,
    schedule_matchweek_jobs,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def run_startup_reconciliation(
    app: Application,
    db: BotDatabase,
    cfg: BotSettings,
) -> None:
    """
    Reconcile bot state straight from NeonDB:
    - On very first deploy (empty bot.announced_events), silently seed historical keys.
    - If a matchweek cutoff passed while the bot was asleep/restarting, enforce cutoff catch-up.
    - Schedule active Matchweek IST deadline timers (-24h, -8.5h, +5s cutoff).
    """
    settings = await db.get_settings()
    if not settings.get("season_live"):
        return

    current_mw = int(settings.get("current_matchweek", 1))
    all_matches = await db.get_matches()
    current_mw_matches = [m for m in all_matches if int(m["matchweek"]) == current_mw]

    if await db.is_announced_empty():
        logger.info("First-boot detected: seeding historical announced_events silently.")
        await db.try_mark_announced("system_bootstrapped")
        for mw in {
            int(m["matchweek"])
            for m in all_matches
            if int(m["matchweek"]) <= current_mw
        }:
            await db.try_mark_announced(f"mw_{mw}_started")
            mw_list = [m for m in all_matches if int(m["matchweek"]) == mw]
            if mw_list and all(
                m.get("status") in ("accepted", "auto_drawn") for m in mw_list
            ):
                await db.try_mark_announced(f"mw_{mw}_recap")
        for m in all_matches:
            st = m.get("status")
            if st in ("accepted", "auto_drawn"):
                await db.try_mark_announced(f"match_{m['id']}_accepted")
            elif st == "submitted":
                sub_ts = str(m.get("submitted_at") or "0")
                await db.try_mark_announced(f"match_{m['id']}_sub_{sub_ts}")
        schedule_matchweek_jobs(app.job_queue, current_mw, current_mw_matches)
        return

    if has_unhandled_expired_cutoff(current_mw, all_matches):
        api = app.bot_data.get("api") if isinstance(getattr(app, "bot_data", None), dict) else None
        await execute_cutoff_with_fallback(app, db, api, cfg, current_mw)
        return

    schedule_matchweek_jobs(app.job_queue, current_mw, current_mw_matches)

    if current_mw > 1:
        prev_mw = current_mw - 1
        prev_mw_matches = [m for m in all_matches if int(m["matchweek"]) == prev_mw]
        if prev_mw_matches and not await db.has_announced(f"mw_{prev_mw}_recap"):
            await publish_matchweek_recap_if_complete(
                app, db, cfg, prev_mw, prev_mw_matches, settings
            )

    if current_mw_matches and not await db.has_announced(f"mw_{current_mw}_started"):
        await publish_matchweek_scoreboard_if_needed(
            app, db, cfg, current_mw, current_mw_matches
        )

    await publish_matchweek_recap_if_complete(
        app, db, cfg, current_mw, current_mw_matches, settings
    )


async def _post_init(app: Application) -> None:
    cfg: BotSettings = app.bot_data["cfg"]
    db: BotDatabase = app.bot_data["db"]

    await db.open()
    await app.bot.delete_webhook(drop_pending_updates=False)
    await app.bot.set_my_commands(
        [
            BotCommand("link", "Link your eFootball account"),
            BotCommand("unlink", "Unlink your account"),
            BotCommand("my", "Your current matchweek fixture(s)"),
            BotCommand("standings", "League standings table"),
            BotCommand("mvp", "Player leaderboard (Points / Goals / Assists)"),
            BotCommand("topgoals", "Top goalscorers"),
            BotCommand("topassists", "Top assist providers"),
            BotCommand("h2h", "Head-to-head team lookup"),
        ]
    )

    await run_startup_reconciliation(app, db, cfg)

    if app.job_queue is not None:
        app.job_queue.run_repeating(
            periodic_deadline_sync_job,
            interval=21600,  # every 6 hours
            first=21600,
            name=SYNC_JOB_NAME,
        )

    if cfg.telegram_group_chat_id == 0:
        logger.warning(
            "TELEGRAM_GROUP_CHAT_ID is 0! Add the bot to your group and send /chatid as an admin."
        )
    else:
        logger.info(
            "24/7 Polling Bot initialized for group %s.", cfg.telegram_group_chat_id
        )


async def _post_shutdown(app: Application) -> None:
    api: LeagueApiClient = app.bot_data["api"]
    db: BotDatabase = app.bot_data["db"]
    await api.close()
    await db.close()


async def _error_handler(update: object, context: object) -> None:
    logger.exception("Unhandled Telegram update error: %s", getattr(context, "error", None))


def build_ptb_application(cfg: BotSettings) -> Application:
    db = BotDatabase(cfg.database_url)
    api = LeagueApiClient(cfg.api_base_url, cfg.bot_webhook_secret)

    app = (
        Application.builder()
        .token(cfg.telegram_bot_token)
        .rate_limiter(AIORateLimiter(max_retries=2))
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.bot_data["cfg"] = cfg
    app.bot_data["db"] = db
    app.bot_data["api"] = api

    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CommandHandler("link", cmd_link))
    app.add_handler(CommandHandler("unlink", cmd_unlink))
    app.add_handler(CommandHandler("my", cmd_my))
    app.add_handler(CommandHandler("standings", cmd_standings))
    app.add_handler(CommandHandler("mvp", cmd_mvp))
    app.add_handler(CommandHandler("topgoals", cmd_topgoals))
    app.add_handler(CommandHandler("topassists", cmd_topassists))
    app.add_handler(CommandHandler("h2h", cmd_h2h))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_error_handler(_error_handler)
    return app


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    cfg = BotSettings.from_env()
    cfg.validate_required()
    ptb_app = build_ptb_application(cfg)
    ptb_app.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
