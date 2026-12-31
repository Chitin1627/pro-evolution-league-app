import asyncio
import html
import logging
from typing import Optional

from telegram import CallbackQuery, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.config import BotSettings
from bot.db import BotDatabase
from bot.formatters import format_h2h_card, format_mvp_card
from bot.handlers.commands import (
    build_h2h_team_keyboard,
    build_unclaimed_link_keyboard,
    is_authorized_group,
)
from bot.image_cards import render_h2h_png, render_mvp_png

logger = logging.getLogger(__name__)


async def _safe_answer(
    query: CallbackQuery, text: Optional[str] = None, show_alert: bool = False
) -> None:
    """Answer a callback query while ignoring expired/stale query-id errors."""
    try:
        await query.answer(text=text, show_alert=show_alert)
    except BadRequest as exc:
        low = str(exc).lower()
        if "query is too old" in low or "query id is invalid" in low:
            logger.debug("Ignored stale callback query answer: %s", exc)
            return
        raise


async def handle_callback_query(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    query = update.callback_query
    if query is None or query.from_user is None or not is_authorized_group(update, cfg):
        if query is not None:
            await _safe_answer(query)
        return

    data = query.data or ""
    db: BotDatabase = context.bot_data["db"]
    caller = query.from_user

    # 1. Tabbed MVP Switcher & Pagination: mvp:<tab>:<page>
    if data.startswith("mvp:"):
        parts = data.split(":")
        if len(parts) == 3 and parts[1] == "noop":
            await _safe_answer(query)
            return
        if len(parts) != 3:
            await _safe_answer(query)
            return
        tab = parts[1]
        page = int(parts[2])
        rows, settings = await asyncio.gather(db.get_leaderboard(), db.get_settings())
        text, kb = format_mvp_card(rows, settings, tab=tab, page=page)
        await _safe_answer(query)
        try:
            if query.message is not None and query.message.photo and kb is not None and "<pre>" in text:
                captions = {
                    "pts": "🌟 <b>MVP Points Leaderboard</b>",
                    "gls": "⚽ <b>Top Goalscorers</b>",
                    "ast": "🎯 <b>Top Assist Providers</b>",
                }
                png_bytes = await asyncio.to_thread(render_mvp_png, rows, tab, page)
                await query.edit_message_media(
                    media=InputMediaPhoto(
                        media=png_bytes,
                        caption=captions.get(tab, "📊 <b>Player Leaderboard</b>"),
                        parse_mode=ParseMode.HTML,
                    ),
                    reply_markup=kb,
                )
            else:
                await query.edit_message_text(
                    text=text, parse_mode=ParseMode.HTML, reply_markup=kb
                )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        return

    # 2. 1-Tap Account Link Pagination: linkp:<caller_id>:<page>
    if data.startswith("linkp:"):
        parts = data.split(":")
        if len(parts) != 3:
            await _safe_answer(query)
            return
        owner_id = int(parts[1])
        page = int(parts[2])
        if caller.id != owner_id:
            await _safe_answer(query, "Run /link to link your own account!", show_alert=False)
            return
        players, links_by_app = await asyncio.gather(
            db.get_leaderboard(), db.get_all_links_by_app_id()
        )
        unclaimed = [p for p in players if int(p["user_id"]) not in links_by_app]
        kb = build_unclaimed_link_keyboard(owner_id, unclaimed, page=page)
        await _safe_answer(query)
        await query.edit_message_reply_markup(reply_markup=kb)
        return

    # 3. 1-Tap Account Link Selection: link:<caller_id>:<app_user_id>
    if data.startswith("link:"):
        if data == "link:noop":
            await _safe_answer(query)
            return
        parts = data.split(":")
        if len(parts) != 3:
            await _safe_answer(query)
            return
        owner_id = int(parts[1])
        app_uid = int(parts[2])
        if caller.id != owner_id:
            await _safe_answer(query, "Run /link to link your own account!", show_alert=False)
            return

        existing_self = await db.get_link_by_tg(caller.id)
        if existing_self is not None:
            await _safe_answer(query, "You are already linked!", show_alert=True)
            return

        existing_claim = await db.get_link_by_app_user(app_uid)
        if existing_claim is not None:
            await _safe_answer(query, "That player was just claimed by someone else!", show_alert=True)
            return

        players = await db.get_leaderboard()
        player = next((p for p in players if int(p["user_id"]) == app_uid), None)
        if player is None:
            await _safe_answer(query, "Player not found.", show_alert=True)
            return

        await db.create_link(
            telegram_user_id=caller.id,
            app_user_id=app_uid,
            telegram_username=caller.username,
            efootball_username=str(player["efootball_username"]),
        )
        await _safe_answer(query, "Account linked!")
        await query.edit_message_text(
            text=(
                f"✅ Linked <a href=\"tg://user?id={caller.id}\">{html.escape(caller.first_name)}</a> "
                f"→ <b>{html.escape(str(player['name']))}</b> (<code>@{html.escape(str(player['efootball_username']))}</code>)!"
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    # 4. 2-Tap Head-to-Head Selection: h2h:<caller_id>:1:<t1> or h2h:<caller_id>:2:<t1>:<t2>
    if data.startswith("h2h:"):
        parts = data.split(":")
        if len(parts) < 4:
            await _safe_answer(query)
            return
        owner_id = int(parts[1])
        step = int(parts[2])
        if caller.id != owner_id:
            await _safe_answer(query, "Run /h2h to check another matchup!", show_alert=False)
            return

        teams = await db.get_teams()
        team_map = {int(t["id"]): t for t in teams}

        if step == 1 and len(parts) == 4:
            t1_id = int(parts[3])
            t1 = team_map.get(t1_id)
            if not t1:
                await _safe_answer(query, "Team not found.", show_alert=True)
                return
            kb = build_h2h_team_keyboard(owner_id, teams, step=2, team1_id=t1_id)
            await _safe_answer(query)
            await query.edit_message_text(
                text=(
                    f"⚔️ <b>Head-to-Head</b>\n"
                    f"Team 1: <b>{html.escape(str(t1['name']))}</b>\n\n"
                    f"Select <b>Team 2</b>:"
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if step == 2 and len(parts) == 5:
            t1_id = int(parts[3])
            t2_id = int(parts[4])
            t1 = team_map.get(t1_id)
            t2 = team_map.get(t2_id)
            if not t1 or not t2:
                await _safe_answer(query, "Team not found.", show_alert=True)
                return
            accepted = await db.get_matches(status="accepted")
            await _safe_answer(query)
            png_bytes = await asyncio.to_thread(render_h2h_png, t1, t2, accepted)
            if query.message is not None:
                await query.message.reply_photo(
                    photo=png_bytes,
                    caption=f"⚔️ <b>{html.escape(str(t1['name']))}</b> vs <b>{html.escape(str(t2['name']))}</b>",
                    parse_mode=ParseMode.HTML,
                )
                try:
                    await query.message.delete()
                except BadRequest:
                    pass
            return

    await _safe_answer(query)
