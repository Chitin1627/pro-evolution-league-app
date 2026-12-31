import asyncio
import difflib
import html
import logging
import re
from typing import Any, Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.ext import ContextTypes

from bot.config import BotSettings
from bot.db import BotDatabase
from bot.formatters import (
    _trunc,
    format_ist_deadline,
    format_mvp_card,
)
from bot.image_cards import (
    render_h2h_png,
    render_mvp_png,
    render_my_png,
    render_standings_png,
)

logger = logging.getLogger(__name__)

LINK_PAGE_SIZE = 20


def is_authorized_group(update: Update, cfg: BotSettings) -> bool:
    chat = update.effective_chat
    if chat is None or cfg.telegram_group_chat_id == 0:
        return False
    return chat.id == cfg.telegram_group_chat_id


def build_unclaimed_link_keyboard(
    caller_id: int,
    unclaimed_players: List[Dict[str, Any]],
    page: int = 0,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(unclaimed_players) + LINK_PAGE_SIZE - 1) // LINK_PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * LINK_PAGE_SIZE
    chunk = unclaimed_players[start : start + LINK_PAGE_SIZE]

    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for p in chunk:
        uid = int(p["user_id"])
        label = _trunc(f"{p['name']} (@{p['efootball_username']})", 28)
        pair.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"link:{caller_id}:{uid}",
            )
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    if total_pages > 1:
        nav: List[InlineKeyboardButton] = []
        if safe_page > 0:
            nav.append(
                InlineKeyboardButton(
                    "◀ Prev", callback_data=f"linkp:{caller_id}:{safe_page - 1}"
                )
            )
        nav.append(
            InlineKeyboardButton(
                f"{safe_page + 1}/{total_pages}", callback_data="link:noop"
            )
        )
        if safe_page < total_pages - 1:
            nav.append(
                InlineKeyboardButton(
                    "Next ▶", callback_data=f"linkp:{caller_id}:{safe_page + 1}"
                )
            )
        rows.append(nav)

    return InlineKeyboardMarkup(rows)


def build_h2h_team_keyboard(
    caller_id: int,
    teams: List[Dict[str, Any]],
    step: int,
    team1_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for t in teams:
        tid = int(t["id"])
        if step == 2 and team1_id is not None and tid == team1_id:
            continue
        cb = (
            f"h2h:{caller_id}:1:{tid}"
            if step == 1
            else f"h2h:{caller_id}:2:{team1_id}:{tid}"
        )
        pair.append(
            InlineKeyboardButton(text=_trunc(str(t["name"]), 26), callback_data=cb)
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    return InlineKeyboardMarkup(rows)


def match_team_fuzzy(query: str, teams: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    q = query.strip().lower()
    if not q:
        return None
    for t in teams:
        if str(t["name"]).lower() == q:
            return t
    sub_hits = [t for t in teams if q in str(t["name"]).lower()]
    if len(sub_hits) == 1:
        return sub_hits[0]

    name_map = {str(t["name"]).lower(): t for t in teams}
    close = difflib.get_close_matches(q, list(name_map.keys()), n=1, cutoff=0.55)
    if close:
        return name_map[close[0]]

    # Word-level fuzzy comparison (e.g. "barca" -> "FC Barcelona 2v2")
    best_team: Optional[Dict[str, Any]] = None
    best_score = 0.0
    for t in teams:
        words = re.findall(r"[a-z0-9]+", str(t["name"]).lower())
        for w in words:
            if len(w) < 3:
                continue
            ratio = difflib.SequenceMatcher(None, q, w).ratio()
            if w.startswith(q[:3]) and len(q) >= 3:
                ratio += 0.12
            if ratio > best_score:
                best_score = ratio
                best_team = t
    if best_score >= 0.60:
        return best_team

    return sub_hits[0] if sub_hits else None


async def _is_group_admin(update: Update) -> bool:
    msg = update.message
    chat = update.effective_chat
    caller = update.effective_user
    if not chat:
        return False
    if msg and msg.sender_chat and msg.sender_chat.id == chat.id:
        return True
    if not caller:
        return False
    member = await chat.get_member(caller.id)
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin setup helper to retrieve TELEGRAM_GROUP_CHAT_ID."""
    msg = update.message
    chat = update.effective_chat
    if not msg or not chat or chat.type == "private":
        return

    if not await _is_group_admin(update):
        return

    await msg.reply_html(
        f"⚙️ <b>Group Configuration ID</b>\n\n"
        f"<code>TELEGRAM_GROUP_CHAT_ID={chat.id}</code>"
    )


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    if not is_authorized_group(update, cfg) or not update.message or not update.effective_user:
        return

    db: BotDatabase = context.bot_data["db"]
    caller = update.effective_user

    existing_self = await db.get_link_by_tg(caller.id)
    if existing_self is not None:
        await update.message.reply_html(
            f"ℹ️ You are already linked to <code>@{html.escape(existing_self.efootball_username)}</code>.\n"
            f"Run <code>/unlink</code> first if you need to switch accounts."
        )
        return

    players, links_by_app = await asyncio.gather(
        db.get_leaderboard(), db.get_all_links_by_app_id()
    )

    if not context.args:
        unclaimed = [p for p in players if int(p["user_id"]) not in links_by_app]
        if not unclaimed:
            await update.message.reply_html(
                "ℹ️ All registered league accounts are currently linked."
            )
            return
        kb = build_unclaimed_link_keyboard(caller.id, unclaimed, page=0)
        await update.message.reply_html(
            f"🔗 <b>{html.escape(caller.first_name)}</b>, tap your eFootball profile below to link:",
            reply_markup=kb,
        )
        return

    target_username = " ".join(context.args).strip().lstrip("@")
    matched_player = next(
        (
            p
            for p in players
            if str(p["efootball_username"]).lower() == target_username.lower()
        ),
        None,
    )
    if matched_player is None:
        await update.message.reply_html(
            f"❌ Player <code>@{html.escape(target_username)}</code> was not found.\n"
            f"Tip: Type <code>/link</code> with no arguments to pick from unclaimed players."
        )
        return

    app_uid = int(matched_player["user_id"])
    claimed_by = links_by_app.get(app_uid)
    if claimed_by is not None:
        await update.message.reply_html(
            f"🔒 <b>{html.escape(str(matched_player['name']))}</b> (<code>@{html.escape(str(matched_player['efootball_username']))}</code>) "
            f"is already linked to another Telegram user."
        )
        return

    await db.create_link(
        telegram_user_id=caller.id,
        app_user_id=app_uid,
        telegram_username=caller.username,
        efootball_username=str(matched_player["efootball_username"]),
    )
    await update.message.reply_html(
        f"✅ Linked <a href=\"tg://user?id={caller.id}\">{html.escape(caller.first_name)}</a> "
        f"→ <b>{html.escape(str(matched_player['name']))}</b> (<code>@{html.escape(str(matched_player['efootball_username']))}</code>)!"
    )


async def cmd_unlink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    msg = update.message
    caller = update.effective_user
    chat = update.effective_chat
    if not is_authorized_group(update, cfg) or not msg or not caller or not chat:
        return

    db: BotDatabase = context.bot_data["db"]

    reply_msg = msg.reply_to_message
    is_user_reply = (
        reply_msg is not None
        and reply_msg.from_user is not None
        and reply_msg.from_user.id != context.bot.id
    )

    if context.args or is_user_reply:
        if not await _is_group_admin(update):
            await msg.reply_html(
                "⛔ Only group administrators can unlink another user. Run <code>/unlink</code> without arguments to unlink yourself."
            )
            return

        if is_user_reply and not context.args:
            assert reply_msg is not None and reply_msg.from_user is not None
            removed = await db.delete_link_by_tg(reply_msg.from_user.id)
        else:
            query = " ".join(context.args).strip()
            removed = await db.delete_link_by_identifier(query)

        if removed is None:
            await msg.reply_html("ℹ️ No matching linked account found.")
            return

        await msg.reply_html(
            f"🔓 Admin unlinked <code>@{html.escape(removed.efootball_username)}</code>."
        )
        return

    removed_self = await db.delete_link_by_tg(caller.id)
    if removed_self is None:
        await msg.reply_html("ℹ️ Your Telegram account is not currently linked.")
        return

    await msg.reply_html(
        f"🔓 Unlinked your account from <code>@{html.escape(removed_self.efootball_username)}</code>."
    )


async def cmd_my(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    if not is_authorized_group(update, cfg) or not update.message or not update.effective_user:
        return

    db: BotDatabase = context.bot_data["db"]
    caller = update.effective_user

    link = await db.get_link_by_tg(caller.id)
    if link is None:
        await update.message.reply_html(
            "🔗 You haven't linked your account yet. Type <code>/link</code> to claim your profile."
        )
        return

    settings = await db.get_settings()
    mw = int(settings.get("current_matchweek", 1))
    matches, links_map = await asyncio.gather(
        db.get_matches(matchweek=mw),
        db.get_all_links_by_app_id(),
    )

    has_any = any(
        link.app_user_id
        in {
            int(p["id"])
            for p in (m.get("home_players", []) + m.get("away_players", []))
            if "id" in p
        }
        for m in matches
    )
    if not has_any:
        players = await db.get_leaderboard()
        if all(int(p["user_id"]) != link.app_user_id for p in players):
            await db.delete_link_by_tg(caller.id)
            await update.message.reply_html(
                "⚠️ Your previous league account no longer exists and was unlinked. Run <code>/link</code> to link again."
            )
            return

    my_matches = [
        m
        for m in matches
        if link.app_user_id
        in {
            int(p["id"])
            for p in (m.get("home_players", []) + m.get("away_players", []))
            if "id" in p
        }
    ]
    png_bytes = await asyncio.to_thread(
        render_my_png, mw, my_matches, link.app_user_id, format_ist_deadline
    )
    await update.message.reply_photo(
        photo=png_bytes,
        caption=f"🎮 <b>Your Matchweek {mw} Fixture(s)</b>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_standings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    if not is_authorized_group(update, cfg) or not update.message:
        return

    db: BotDatabase = context.bot_data["db"]
    rows = await db.get_standings()
    png_bytes = await asyncio.to_thread(render_standings_png, rows)
    await update.message.reply_photo(
        photo=png_bytes,
        caption="🏆 <b>League Standings</b>",
        parse_mode=ParseMode.HTML,
    )


async def _handle_leaderboard_cmd(
    update: Update, context: ContextTypes.DEFAULT_TYPE, initial_tab: str
) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    if not is_authorized_group(update, cfg) or not update.message:
        return

    db: BotDatabase = context.bot_data["db"]
    rows, settings = await asyncio.gather(db.get_leaderboard(), db.get_settings())
    text, kb = format_mvp_card(rows, settings, tab=initial_tab, page=0)
    if kb is None or "<pre>" not in text:
        await update.message.reply_html(text, reply_markup=kb)
        return

    captions = {
        "pts": "🌟 <b>MVP Points Leaderboard</b>",
        "gls": "⚽ <b>Top Goalscorers</b>",
        "ast": "🎯 <b>Top Assist Providers</b>",
    }
    png_bytes = await asyncio.to_thread(render_mvp_png, rows, initial_tab, 0)
    await update.message.reply_photo(
        photo=png_bytes,
        caption=captions.get(initial_tab, "📊 <b>Player Leaderboard</b>"),
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def cmd_mvp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _handle_leaderboard_cmd(update, context, "pts")


async def cmd_topgoals(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _handle_leaderboard_cmd(update, context, "gls")


async def cmd_topassists(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _handle_leaderboard_cmd(update, context, "ast")


async def cmd_h2h(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: BotSettings = context.bot_data["cfg"]
    if not is_authorized_group(update, cfg) or not update.message or not update.effective_user:
        return

    db: BotDatabase = context.bot_data["db"]
    teams = await db.get_teams()
    if len(teams) < 2:
        await update.message.reply_html(
            "⚔️ <b>Head-to-Head</b>\n\n<i>At least 2 formed teams are required.</i>"
        )
        return

    if not context.args:
        kb = build_h2h_team_keyboard(update.effective_user.id, teams, step=1)
        await update.message.reply_html(
            "⚔️ <b>Head-to-Head</b> — Select <b>Team 1</b>:",
            reply_markup=kb,
        )
        return

    raw = " ".join(context.args).strip()
    parts = re.split(r"\s+vs\.?\s+", raw, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        kb = build_h2h_team_keyboard(update.effective_user.id, teams, step=1)
        await update.message.reply_html(
            "💡 Use <code>/h2h Team A vs Team B</code> or pick <b>Team 1</b> below:",
            reply_markup=kb,
        )
        return

    t1 = match_team_fuzzy(parts[0], teams)
    t2 = match_team_fuzzy(parts[1], teams)
    if not t1 or not t2 or int(t1["id"]) == int(t2["id"]):
        kb = build_h2h_team_keyboard(update.effective_user.id, teams, step=1)
        await update.message.reply_html(
            "❓ Couldn't match two distinct teams from that input. Pick <b>Team 1</b> below:",
            reply_markup=kb,
        )
        return

    accepted = await db.get_matches(status="accepted")
    png_bytes = await asyncio.to_thread(render_h2h_png, t1, t2, accepted)
    await update.message.reply_photo(
        photo=png_bytes,
        caption=f"⚔️ <b>{html.escape(str(t1['name']))}</b> vs <b>{html.escape(str(t2['name']))}</b>",
        parse_mode=ParseMode.HTML,
    )
