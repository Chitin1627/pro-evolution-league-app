import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional

from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import Application, ContextTypes, JobQueue

from bot.api_client import LeagueApiClient
from bot.config import BotSettings
from bot.db import BotDatabase
from bot.formatters import (
    build_url_keyboard,
    format_deadline_reminder,
    format_matchweek_scoreboard,
    parse_utc_iso,
)
from bot.image_cards import render_recap_png

logger = logging.getLogger(__name__)

JOB_PREFIX = "mw_dl_"
SYNC_JOB_NAME = "periodic_deadline_sync"


def cancel_all_deadline_jobs(job_queue: Optional[JobQueue]) -> int:
    if job_queue is None:
        return 0
    removed = 0
    for job in list(job_queue.jobs()):
        if job.name and job.name.startswith(JOB_PREFIX):
            job.schedule_removal()
            removed += 1
    return removed


def schedule_matchweek_jobs(
    job_queue: Optional[JobQueue],
    matchweek: int,
    matches: List[Dict[str, Any]],
    now_utc: Optional[datetime] = None,
) -> int:
    """
    Cancel stale deadline jobs and schedule exact 24/7 one-shot tasks for:
    - deadline - 24h   (pending + unverified submitted reminder)
    - deadline - 8.5h  (final cutoff warning)
    - deadline + 5s    (tries Render wakeup, falls back to direct NeonDB cutoff)
    """
    if job_queue is None:
        return 0

    cancel_all_deadline_jobs(job_queue)

    all_deadlines = [
        dt
        for dt in (parse_utc_iso(m.get("deadline")) for m in matches)
        if dt is not None
    ]
    if not all_deadlines:
        return 0

    now = now_utc or datetime.now(timezone.utc)
    future_deadlines = [dt for dt in all_deadlines if dt > now - timedelta(seconds=10)]
    if not future_deadlines:
        return 0

    target_dl = min(future_deadlines)
    dl_iso = target_dl.strftime("%Y-%m-%dT%H:%M:%SZ")
    scheduled_count = 0

    t_24h = target_dl - timedelta(hours=24)
    if t_24h > now:
        job_queue.run_once(
            send_deadline_reminder_job,
            when=t_24h,
            name=f"{JOB_PREFIX}{matchweek}_24h",
            data={
                "matchweek": matchweek,
                "label": "24 Hours",
                "key_tag": "24h",
                "deadline_iso": dl_iso,
            },
        )
        scheduled_count += 1

    t_8_5h = target_dl - timedelta(hours=8, minutes=30)
    if t_8_5h > now:
        job_queue.run_once(
            send_deadline_reminder_job,
            when=t_8_5h,
            name=f"{JOB_PREFIX}{matchweek}_8_5h",
            data={
                "matchweek": matchweek,
                "label": "8.5 Hours",
                "key_tag": "8_5h",
                "deadline_iso": dl_iso,
            },
        )
        scheduled_count += 1

    t_wakeup = max(target_dl + timedelta(seconds=5), now + timedelta(seconds=2))
    if target_dl + timedelta(minutes=5) > now:
        job_queue.run_once(
            trigger_cutoff_wakeup_job,
            when=t_wakeup,
            name=f"{JOB_PREFIX}{matchweek}_wakeup",
            data={"matchweek": matchweek},
        )
        scheduled_count += 1

    return scheduled_count


async def _send_group_html(
    app: Application, cfg: BotSettings, text: str, reply_markup: Any = None
):
    if cfg.telegram_group_chat_id == 0:
        return None
    for attempt in range(2):
        try:
            return await app.bot.send_message(
                chat_id=cfg.telegram_group_chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except RetryAfter as exc:
            if attempt == 0:
                await asyncio.sleep(float(exc.retry_after) + 1.0)
                continue
            raise


async def update_pinned_scoreboard_bot(
    app: Application,
    db: BotDatabase,
    cfg: BotSettings,
    matchweek: int,
    matches: List[Dict[str, Any]],
) -> None:
    if cfg.telegram_group_chat_id == 0 or not matches:
        return
    pinned_id = await db.get_pin(matchweek)
    if pinned_id is None:
        return

    links_map = await db.get_all_links_by_app_id()
    new_html = format_matchweek_scoreboard(matchweek, matches, links_map)
    try:
        await app.bot.edit_message_text(
            chat_id=cfg.telegram_group_chat_id,
            message_id=pinned_id,
            text=new_html,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        low = str(exc).lower()
        if "message is not modified" in low:
            return
        if "message to edit not found" in low or "message_id_invalid" in low:
            await db.delete_pin(matchweek)
    except TelegramError as exc:
        logger.warning("Could not edit pinned scoreboard for MW%s: %s", matchweek, exc)


async def publish_matchweek_scoreboard_if_needed(
    app: Application,
    db: BotDatabase,
    cfg: BotSettings,
    matchweek: int,
    matches: List[Dict[str, Any]],
) -> None:
    if cfg.telegram_group_chat_id == 0 or not matches:
        return
    if not await db.try_mark_announced(f"mw_{matchweek}_started"):
        await update_pinned_scoreboard_bot(app, db, cfg, matchweek, matches)
        return

    pins = await db.get_all_pins()
    for old_mw, old_msg_id in pins.items():
        if old_mw == matchweek:
            continue
        try:
            await app.bot.unpin_chat_message(
                chat_id=cfg.telegram_group_chat_id, message_id=old_msg_id
            )
        except TelegramError:
            pass
        await db.delete_pin(old_mw)

    links_map = await db.get_all_links_by_app_id()
    sent = await _send_group_html(
        app, cfg, format_matchweek_scoreboard(matchweek, matches, links_map)
    )
    if sent is not None:
        await db.upsert_pin(matchweek, sent.message_id)
        try:
            await app.bot.pin_chat_message(
                chat_id=cfg.telegram_group_chat_id,
                message_id=sent.message_id,
                disable_notification=True,
            )
        except TelegramError as exc:
            logger.warning("Could not pin MW%s scoreboard: %s", matchweek, exc)


async def publish_matchweek_recap_if_complete(
    app: Application,
    db: BotDatabase,
    cfg: BotSettings,
    matchweek: int,
    matches: List[Dict[str, Any]],
    settings: Dict[str, Any],
) -> None:
    if cfg.telegram_group_chat_id == 0 or not matches:
        return
    if not all(m.get("status") in ("accepted", "auto_drawn") for m in matches):
        return
    if not await db.try_mark_announced(f"mw_{matchweek}_recap"):
        return

    png_bytes = await asyncio.to_thread(render_recap_png, matchweek, matches, settings)
    if cfg.telegram_group_chat_id == 0:
        return
    for attempt in range(2):
        try:
            await app.bot.send_photo(
                chat_id=cfg.telegram_group_chat_id,
                photo=png_bytes,
                caption=f"🏁 <b>Matchweek {matchweek} Complete!</b>",
                parse_mode=ParseMode.HTML,
            )
            return
        except RetryAfter as exc:
            if attempt == 0:
                await asyncio.sleep(float(exc.retry_after) + 1.0)
                continue
            raise


async def send_deadline_reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    data: Dict[str, Any] = context.job.data or {}  # type: ignore[assignment]
    mw = int(data["matchweek"])
    label = str(data["label"])
    key_tag = str(data["key_tag"])
    dl_iso = str(data["deadline_iso"])

    cfg: BotSettings = context.bot_data["cfg"]
    db: BotDatabase = context.bot_data["db"]
    if cfg.telegram_group_chat_id == 0:
        return

    event_key = f"reminder_mw{mw}_{key_tag}_{dl_iso}"
    if await db.has_announced(event_key):
        return

    try:
        matches = await db.get_matches(matchweek=mw)
        links_map = await db.get_all_links_by_app_id()
        text = format_deadline_reminder(mw, label, dl_iso, matches, links_map)
        if not text:
            await db.try_mark_announced(event_key)
            return

        if not await db.try_mark_announced(event_key):
            return

        kb = build_url_keyboard("⚽ Open League Web App", cfg.app_public_url)
        await _send_group_html(context.application, cfg, text, reply_markup=kb)
    except Exception:
        logger.exception("Failed executing IST deadline reminder job for MW%s (%s)", mw, key_tag)


def has_unhandled_expired_cutoff(
    current_mw: int,
    all_matches: List[Dict[str, Any]],
    now_utc: Optional[datetime] = None,
) -> bool:
    """
    Return True if the active matchweek has passed its deadline while either:
    - at least one match up to `current_mw` is still 'pending' past its deadline, OR
    - all matches in `current_mw` have expired and `current_mw + 1` exists (needs rollover).
    """
    now = now_utc or datetime.now(timezone.utc)
    for m in all_matches:
        if int(m.get("matchweek", 0)) <= current_mw and m.get("status") == "pending":
            dl = parse_utc_iso(m.get("deadline"))
            if dl is not None and now > dl:
                return True

    mw_matches = [m for m in all_matches if int(m.get("matchweek", 0)) == current_mw]
    if not mw_matches:
        return False

    mw_deadlines = [parse_utc_iso(m.get("deadline")) for m in mw_matches]
    if any(dl is None or now <= dl for dl in mw_deadlines):
        return False

    return any(int(m.get("matchweek", 0)) == current_mw + 1 for m in all_matches)


async def execute_cutoff_with_fallback(
    app: Application,
    db: BotDatabase,
    api: Optional[LeagueApiClient],
    cfg: BotSettings,
    mw: int,
) -> None:
    """
    Wake Render (`GET /api/matches` with 1 retry) or fall back to direct NeonDB
    cutoff enforcement + scoreboard/recap publishing, then schedule next matchweek's jobs.
    """
    woke_render = await api.wake_render_for_cutoff(mw) if api is not None else False
    if woke_render:
        logger.info("Render wakeup succeeded for MW%s cutoff.", mw)
        await asyncio.sleep(2.5)
        # Safety net: if Render didn't have Telegram push configured, publish recap/scoreboard here
        settings = await db.get_settings()
        mw_matches = await db.get_matches(matchweek=mw)
        await publish_matchweek_recap_if_complete(
            app, db, cfg, mw, mw_matches, settings
        )
        if settings.get("season_live"):
            active_mw = int(settings.get("current_matchweek", 1))
            if active_mw != mw:
                active_matches = await db.get_matches(matchweek=active_mw)
                await publish_matchweek_scoreboard_if_needed(
                    app, db, cfg, active_mw, active_matches
                )
    else:
        logger.warning(
            "Render wakeup unavailable for MW%s; executing direct NeonDB cutoff fallback.",
            mw,
        )
        affected_mws, new_mw = await db.enforce_cutoff_fallback()
        settings = await db.get_settings()
        for affected_mw in sorted(affected_mws | {mw}):
            mw_matches = await db.get_matches(matchweek=affected_mw)
            await update_pinned_scoreboard_bot(
                app, db, cfg, affected_mw, mw_matches
            )
            await publish_matchweek_recap_if_complete(
                app, db, cfg, affected_mw, mw_matches, settings
            )
        if new_mw is not None:
            new_matches = await db.get_matches(matchweek=new_mw)
            await publish_matchweek_scoreboard_if_needed(
                app, db, cfg, new_mw, new_matches
            )

    fresh_settings = await db.get_settings()
    if fresh_settings.get("season_live"):
        active_mw = int(fresh_settings.get("current_matchweek", 1))
        active_matches = await db.get_matches(matchweek=active_mw)
        schedule_matchweek_jobs(app.job_queue, active_mw, active_matches)


async def trigger_cutoff_wakeup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    At `deadline + 5s`:
    1. Try waking Render (`GET /api/matches` with 1 retry) so Render clears cache & pushes Telegram updates.
    2. If Render is blocked (403 Cloudflare) or unreachable, fall back to enforcing 0-0 auto-draws
       and matchweek advancement directly in NeonDB and publishing Recap + new Scoreboard from the bot.
    3. Re-sync next matchweek's IST reminder timers from NeonDB.
    """
    data: Dict[str, Any] = context.job.data or {}  # type: ignore[assignment]
    mw = int(data.get("matchweek", 1))
    cfg: BotSettings = context.bot_data["cfg"]
    db: BotDatabase = context.bot_data["db"]
    api: Optional[LeagueApiClient] = context.bot_data.get("api")

    try:
        await execute_cutoff_with_fallback(context.application, db, api, cfg, mw)
    except Exception:
        logger.exception("Cutoff wakeup / fallback handler failed for MW%s.", mw)


async def periodic_deadline_sync_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs once every 6 hours to pick up any mid-week Admin schedule changes or missed cutoffs."""
    cfg: BotSettings = context.bot_data["cfg"]
    db: BotDatabase = context.bot_data["db"]
    api: Optional[LeagueApiClient] = context.bot_data.get("api")
    try:
        settings = await db.get_settings()
        if not settings.get("season_live"):
            cancel_all_deadline_jobs(context.application.job_queue)
            return
        active_mw = int(settings.get("current_matchweek", 1))
        all_matches = await db.get_matches()
        if has_unhandled_expired_cutoff(active_mw, all_matches):
            await execute_cutoff_with_fallback(
                context.application, db, api, cfg, active_mw
            )
            return
        active_matches = [m for m in all_matches if int(m["matchweek"]) == active_mw]
        schedule_matchweek_jobs(
            context.application.job_queue, active_mw, active_matches
        )
    except Exception:
        logger.exception("Periodic 6-hour deadline sync failed.")
