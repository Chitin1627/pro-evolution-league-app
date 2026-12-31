from datetime import datetime, timedelta, timezone
import html
import io
import json
import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal

logger = logging.getLogger(__name__)

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30))

_RETRY_DELAYS = (1.0, 3.0, 8.0)


def is_telegram_push_configured() -> bool:
    token = (settings.TELEGRAM_BOT_TOKEN or "").strip()
    raw_chat = (settings.TELEGRAM_GROUP_CHAT_ID or "").strip()
    if not token or not raw_chat:
        return False
    try:
        return int(raw_chat) != 0
    except ValueError:
        return False


def _table_names(db: Session) -> Tuple[str, str, str, bool]:
    is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
    if is_pg:
        return (
            "bot.player_links",
            "bot.announced_events",
            "bot.matchweek_pins",
            True,
        )
    return (
        "bot_player_links",
        "bot_announced_events",
        "bot_matchweek_pins",
        False,
    )


def ensure_bot_tables(db: Session) -> Tuple[str, str, str]:
    t_links, t_events, t_pins, is_pg = _table_names(db)
    if is_pg:
        db.execute(text("CREATE SCHEMA IF NOT EXISTS bot"))
        db.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {t_links} (
                    telegram_user_id   BIGINT PRIMARY KEY,
                    app_user_id        INTEGER UNIQUE NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
                    telegram_username  TEXT,
                    efootball_username TEXT NOT NULL,
                    linked_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        db.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {t_events} (
                    event_key  TEXT PRIMARY KEY,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        db.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {t_pins} (
                    matchweek         INTEGER PRIMARY KEY,
                    pinned_message_id BIGINT NOT NULL,
                    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
    else:
        db.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {t_links} (
                    telegram_user_id   INTEGER PRIMARY KEY,
                    app_user_id        INTEGER UNIQUE NOT NULL,
                    telegram_username  TEXT,
                    efootball_username TEXT NOT NULL,
                    linked_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        db.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {t_events} (
                    event_key  TEXT PRIMARY KEY,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        db.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {t_pins} (
                    matchweek         INTEGER PRIMARY KEY,
                    pinned_message_id INTEGER NOT NULL,
                    updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
    db.commit()
    return t_links, t_events, t_pins


def _get_links_map(db: Session, t_links: str) -> Dict[int, int]:
    """Return mapping of app_user_id -> telegram_user_id."""
    rows = db.execute(
        text(f"SELECT app_user_id, telegram_user_id FROM {t_links}")
    ).fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


def _try_mark_announced(db: Session, t_events: str, event_key: str) -> bool:
    is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
    if is_pg:
        res = db.execute(
            text(
                f"""
                INSERT INTO {t_events} (event_key)
                VALUES (:k)
                ON CONFLICT (event_key) DO NOTHING
                RETURNING event_key
                """
            ),
            {"k": event_key},
        ).fetchone()
        db.commit()
        return res is not None

    exists = db.execute(
        text(f"SELECT 1 FROM {t_events} WHERE event_key = :k"),
        {"k": event_key},
    ).fetchone()
    if exists is not None:
        return False
    db.execute(text(f"INSERT INTO {t_events} (event_key) VALUES (:k)"), {"k": event_key})
    db.commit()
    return True


def _clear_season_state(db: Session, t_events: str, t_pins: str) -> None:
    db.execute(text(f"DELETE FROM {t_events}"))
    db.execute(text(f"DELETE FROM {t_pins}"))
    db.commit()


def _get_pin(db: Session, t_pins: str, matchweek: int) -> Optional[int]:
    row = db.execute(
        text(f"SELECT pinned_message_id FROM {t_pins} WHERE matchweek = :mw"),
        {"mw": matchweek},
    ).fetchone()
    return int(row[0]) if row else None


def _get_all_pins(db: Session, t_pins: str) -> Dict[int, int]:
    rows = db.execute(
        text(f"SELECT matchweek, pinned_message_id FROM {t_pins} ORDER BY matchweek ASC")
    ).fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


def _upsert_pin(db: Session, t_pins: str, matchweek: int, message_id: int) -> None:
    existing = _get_pin(db, t_pins, matchweek)
    if existing is None:
        db.execute(
            text(
                f"INSERT INTO {t_pins} (matchweek, pinned_message_id) VALUES (:mw, :mid)"
            ),
            {"mw": matchweek, "mid": message_id},
        )
    else:
        db.execute(
            text(
                f"UPDATE {t_pins} SET pinned_message_id = :mid WHERE matchweek = :mw"
            ),
            {"mw": matchweek, "mid": message_id},
        )
    db.commit()


def _delete_pin(db: Session, t_pins: str, matchweek: int) -> None:
    db.execute(text(f"DELETE FROM {t_pins} WHERE matchweek = :mw"), {"mw": matchweek})
    db.commit()


# ---------------------------------------------------------------------------
# HTML Message Formatters (Matching bot/formatters.py)
# ---------------------------------------------------------------------------
def _parse_utc_iso(iso_str: Optional[str]) -> Optional[datetime]:
    if not iso_str:
        return None
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_ist_deadline(iso_str: Optional[str]) -> str:
    dt = _parse_utc_iso(iso_str)
    if dt is None:
        return "TBD"
    return dt.astimezone(IST).strftime("%a, %d %b • %I:%M %p IST")


def _mention_player(
    player: Dict[str, Any],
    links_map: Dict[int, int],
    show_efootball: bool = False,
) -> str:
    uid = int(player.get("id") or player.get("user_id") or 0)
    raw_name = player.get("name") or player.get("user_name") or f"Player #{uid}"
    esc_name = html.escape(str(raw_name))
    ef_user = player.get("efootball_username") or ""
    tg_id = links_map.get(uid)
    base = f'<a href="tg://user?id={tg_id}">{esc_name}</a>' if tg_id else esc_name
    if show_efootball and ef_user:
        return f"{base} (<code>@{html.escape(str(ef_user))}</code>)"
    return base


def _status_badge(match: Dict[str, Any]) -> str:
    st = str(match.get("status", "pending")).lower()
    hs = match.get("home_score")
    as_ = match.get("away_score")
    if st == "accepted":
        return f"✅ <b>{hs} - {as_}</b>"
    if st == "submitted":
        return f"📝 <b>{hs} - {as_}</b> <i>(Verify)</i>"
    if st == "disputed":
        return f"⚠️ <b>{hs} - {as_}</b> <i>(Disputed)</i>"
    if st == "auto_drawn":
        return "⚖️ <b>0 - 0</b> <i>(Auto-Draw)</i>"
    return "⏳ <i>vs</i>"


def _format_scoreboard(
    matchweek: int, matches: List[Dict[str, Any]], links_map: Dict[int, int]
) -> str:
    if not matches:
        return f"📅 <b>Matchweek {matchweek} Fixtures</b>\n\n<i>No fixtures scheduled.</i>"
    deadlines = [m.get("deadline") for m in matches if m.get("deadline")]
    dl_text = _format_ist_deadline(deadlines[0]) if deadlines else "TBD"
    done_count = sum(
        1 for m in matches if str(m.get("status", "")).lower() in ("accepted", "auto_drawn")
    )
    blocks = [
        f"📅 <b>Matchweek {matchweek} — Live Scoreboard</b> ({done_count}/{len(matches)} Complete)\n"
        f"⏰ <b>Cutoff:</b> {html.escape(dl_text)}\n"
    ]
    for idx, m in enumerate(matches, start=1):
        ht = html.escape(str(m.get("home_team_name", "Home")))
        at = html.escape(str(m.get("away_team_name", "Away")))
        badge = _status_badge(m)
        hp = " &amp; ".join(_mention_player(p, links_map) for p in m.get("home_players", []))
        ap = " &amp; ".join(_mention_player(p, links_map) for p in m.get("away_players", []))
        blocks.append(
            f"{idx}. <b>{ht}</b> {badge} <b>{at}</b>\n"
            f"   🏠 {hp}\n"
            f"   ✈️ {ap}"
        )
    return "\n\n".join(blocks)


def _format_submitted(
    match: Dict[str, Any], links_map: Dict[int, int], is_update: bool
) -> str:
    prefix = "🔄 <b>Updated Score Submission</b>" if is_update else "📝 <b>Match Score Submitted</b>"
    mw = match.get("matchweek", "?")
    ht = html.escape(str(match.get("home_team_name", "Home")))
    at = html.escape(str(match.get("away_team_name", "Away")))
    hs = match.get("home_score", 0)
    as_ = match.get("away_score", 0)
    away_tags = ", ".join(
        _mention_player(p, links_map, show_efootball=True)
        for p in match.get("away_players", [])
    )
    return (
        f"{prefix} • <i>Matchweek {mw}</i>\n"
        f"<blockquote>🏟 <b>{ht}</b>  <code>{hs} - {as_}</code>  <b>{at}</b></blockquote>\n"
        f"👉 <b>Verify ({away_tags}):</b> Accept or dispute this score on the Web App."
    )


def _format_accepted(
    match: Dict[str, Any],
    sys_cfg: Dict[str, Any],
    links_map: Dict[int, int],
    is_update: bool,
) -> str:
    st = str(match.get("status", "accepted")).lower()
    if is_update:
        prefix = "⚖️ <b>Admin Score Override</b>"
    elif st == "auto_drawn":
        prefix = "⚖️ <b>Match Auto-Drawn (0 - 0)</b>"
    else:
        prefix = "✅ <b>Official Match Result</b>"

    mw = match.get("matchweek", "?")
    ht = html.escape(str(match.get("home_team_name", "Home")))
    at = html.escape(str(match.get("away_team_name", "Away")))
    hs = match.get("home_score", 0)
    as_ = match.get("away_score", 0)

    track_pts = bool(sys_cfg.get("track_points", True))
    track_gls = bool(sys_cfg.get("track_goals", True))
    track_ast = bool(sys_cfg.get("track_assists", True))

    stat_lines: List[str] = []
    if track_pts or track_gls or track_ast:
        for ps in match.get("player_stats", []):
            pts = int(ps.get("total_points", 0))
            gls = int(ps.get("goals", 0))
            ast = int(ps.get("assists", 0))
            if pts == 0 and gls == 0 and ast == 0:
                continue
            parts: List[str] = []
            if track_pts:
                parts.append(f"{pts} pts")
            if track_gls and gls > 0:
                parts.append(f"⚽ {gls}")
            if track_ast and ast > 0:
                parts.append(f"🎯 {ast}")
            if parts:
                stat_lines.append(f"• {_mention_player(ps, links_map)} — {' • '.join(parts)}")

    body = (
        f"{prefix} • <i>Matchweek {mw}</i>\n"
        f"<blockquote>🏟 <b>{ht}</b>  <code>{hs} - {as_}</code>  <b>{at}</b></blockquote>"
    )
    if stat_lines:
        body += "\n<b>Player Stats</b>\n" + "\n".join(stat_lines)
    return body


def _format_disputed(match: Dict[str, Any]) -> str:
    mw = match.get("matchweek", "?")
    ht = html.escape(str(match.get("home_team_name", "Home")))
    at = html.escape(str(match.get("away_team_name", "Away")))
    hs = match.get("home_score", 0)
    as_ = match.get("away_score", 0)
    return (
        f"⚠️ <b>Match Result Disputed</b> • <i>Matchweek {mw}</i>\n"
        f"<blockquote>🏟 <b>{ht}</b>  <code>{hs} - {as_}</code>  <b>{at}</b></blockquote>\n"
        f"<i>Flagged for League Commissioner review.</i>"
    )


def _format_recap(
    matchweek: int,
    matches: List[Dict[str, Any]],
    sys_cfg: Dict[str, Any],
    links_map: Dict[int, int],
) -> str:
    accepted = [m for m in matches if str(m.get("status", "")).lower() == "accepted"]
    auto_drawn_cnt = sum(
        1 for m in matches if str(m.get("status", "")).lower() == "auto_drawn"
    )
    total_goals = sum(
        int(m.get("home_score") or 0) + int(m.get("away_score") or 0) for m in accepted
    )

    decisive = [
        m
        for m in accepted
        if abs(int(m.get("home_score") or 0) - int(m.get("away_score") or 0)) > 0
    ]
    if decisive:
        best_m = max(
            decisive,
            key=lambda m: (
                abs(int(m.get("home_score") or 0) - int(m.get("away_score") or 0)),
                int(m.get("home_score") or 0) + int(m.get("away_score") or 0),
            ),
        )
        hs = int(best_m.get("home_score") or 0)
        as_ = int(best_m.get("away_score") or 0)
        ht = html.escape(str(best_m.get("home_team_name", "Home")))
        at = html.escape(str(best_m.get("away_team_name", "Away")))
        biggest_win_str = f"<b>{ht}</b> <code>{hs} - {as_}</code> <b>{at}</b>"
    else:
        biggest_win_str = "<i>No decisive wins (all matches drawn)</i>"

    track_pts = bool(sys_cfg.get("track_points", True))
    track_gls = bool(sys_cfg.get("track_goals", True))
    track_ast = bool(sys_cfg.get("track_assists", True))

    agg_players: Dict[int, Dict[str, Any]] = {}
    for m in accepted:
        for st in m.get("player_stats", []):
            uid = int(st["user_id"])
            entry = agg_players.setdefault(
                uid,
                {
                    "user_id": uid,
                    "user_name": st.get("user_name") or f"Player #{uid}",
                    "efootball_username": st.get("efootball_username") or "",
                    "pts": 0,
                    "gls": 0,
                    "ast": 0,
                },
            )
            entry["pts"] += int(st.get("total_points") or 0)
            entry["gls"] += int(st.get("goals") or 0)
            entry["ast"] += int(st.get("assists") or 0)

    potw_str = "<i>N/A</i>"
    if agg_players and (track_pts or track_gls or track_ast):
        def _potw_key(p: Dict[str, Any]) -> Tuple[int, int, int]:
            if track_pts:
                return (p["pts"], p["gls"], p["ast"])
            return (p["gls"] + p["ast"], p["gls"], p["ast"])

        best_p = max(agg_players.values(), key=_potw_key)
        if _potw_key(best_p)[0] > 0:
            p_mention = _mention_player(best_p, links_map)
            stat_bits: List[str] = []
            if track_pts and best_p["pts"] > 0:
                stat_bits.append(f"{best_p['pts']} pts")
            if track_gls and best_p["gls"] > 0:
                stat_bits.append(f"⚽ {best_p['gls']}")
            if track_ast and best_p["ast"] > 0:
                stat_bits.append(f"🎯 {best_p['ast']}")
            potw_str = f"{p_mention} ({' | '.join(stat_bits)})"

    extra = f" • {auto_drawn_cnt} Auto-Draw(s)" if auto_drawn_cnt else ""
    card_lines = [
        f"🏟 Matches Played: <b>{len(accepted)}/{len(matches)}</b>{extra}",
        f"⚽ Total Goals: <b>{total_goals}</b>",
        f"💥 Biggest Win: {biggest_win_str}",
        f"🌟 Player of the Week: {potw_str}",
    ]

    if track_gls:
        max_gls = max((p["gls"] for p in agg_players.values()), default=0)
        if max_gls > 0:
            scorers = ", ".join(
                _mention_player(p, links_map)
                for p in agg_players.values()
                if p["gls"] == max_gls
            )
            scorer_str = f"{scorers} ({max_gls})"
        else:
            scorer_str = "<i>N/A</i>"
        card_lines.append(f"🥇 Top Scorer (Week): {scorer_str}")

    if track_ast:
        max_ast = max((p["ast"] for p in agg_players.values()), default=0)
        if max_ast > 0:
            assisters = ", ".join(
                _mention_player(p, links_map)
                for p in agg_players.values()
                if p["ast"] == max_ast
            )
            assister_str = f"{assisters} ({max_ast})"
        else:
            assister_str = "<i>N/A</i>"
        card_lines.append(f"🎯 Top Assister (Week): {assister_str}")

    return (
        f"🏁 <b>Matchweek {matchweek} Complete!</b>\n"
        f"<blockquote>" + "\n".join(card_lines) + "</blockquote>"
    )


# ---------------------------------------------------------------------------
# Telegram Bot REST API Caller & Event Dispatcher
# ---------------------------------------------------------------------------
def call_telegram_api(
    method: str, body: Dict[str, Any]
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    token = (settings.TELEGRAM_BOT_TOKEN or "").strip()
    url = f"https://api.telegram.org/bot{token}/{method}"
    raw_bytes = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}

    for attempt in range(len(_RETRY_DELAYS) + 1):
        req = urllib.request.Request(url, data=raw_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                if parsed.get("ok"):
                    return True, parsed.get("result"), ""
                return False, None, str(parsed.get("description") or "")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8")
                err_json = json.loads(err_body)
                desc = str(err_json.get("description") or err_body)
                if exc.code == 429:
                    retry_after = float(
                        (err_json.get("parameters") or {}).get("retry_after") or 2.0
                    )
                    time.sleep(retry_after + 1.0)
                    continue
                if 400 <= exc.code < 500:
                    return False, None, desc
            except Exception:
                desc = err_body or str(exc)
            logger.warning("Telegram API %s HTTP %s: %s", method, exc.code, desc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("Telegram API %s network error on attempt %d: %s", method, attempt + 1, exc)

        if attempt < len(_RETRY_DELAYS):
            time.sleep(_RETRY_DELAYS[attempt])

    return False, None, "Max retries exceeded"


def _render_recap_png_if_available(
    matchweek: int, matches: List[Dict[str, Any]], sys_cfg: Dict[str, Any]
) -> Optional[bytes]:
    """Render the Matchweek Recap PNG using Pillow if installed, else return None."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    if not hasattr(Image, "new"):
        return None

    bg = (15, 23, 42)
    card_bg = (30, 41, 59)
    row_alt = (23, 33, 51)
    border = (51, 65, 85)
    white = (248, 250, 252)
    muted = (148, 163, 184)
    emerald = (52, 211, 153)
    gold = (251, 191, 36)
    blue = (96, 165, 250)

    def _font(size: int, bold: bool = False):
        cands = (
            (
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "C:/Windows/Fonts/segoeuib.ttf",
                "C:/Windows/Fonts/arialbd.ttf",
            )
            if bold
            else (
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                "C:/Windows/Fonts/segoeui.ttf",
                "C:/Windows/Fonts/arial.ttf",
            )
        )
        for p in cands:
            if Path(p).is_file():
                try:
                    return ImageFont.truetype(p, size=size)
                except OSError:
                    continue
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    accepted = [m for m in matches if str(m.get("status", "")).lower() == "accepted"]
    auto_drawn_cnt = sum(
        1 for m in matches if str(m.get("status", "")).lower() == "auto_drawn"
    )
    total_goals = sum(
        int(m.get("home_score") or 0) + int(m.get("away_score") or 0) for m in accepted
    )
    decisive = [
        m
        for m in accepted
        if abs(int(m.get("home_score") or 0) - int(m.get("away_score") or 0)) > 0
    ]
    if decisive:
        best_m = max(
            decisive,
            key=lambda m: (
                abs(int(m.get("home_score") or 0) - int(m.get("away_score") or 0)),
                int(m.get("home_score") or 0) + int(m.get("away_score") or 0),
            ),
        )
        biggest_win = (
            f"{best_m.get('home_team_name', 'Home')} "
            f"{best_m.get('home_score', 0)} - {best_m.get('away_score', 0)} "
            f"{best_m.get('away_team_name', 'Away')}"
        )
    else:
        biggest_win = "No decisive wins (all drawn)"

    track_pts = bool(sys_cfg.get("track_points", True))
    track_gls = bool(sys_cfg.get("track_goals", True))
    track_ast = bool(sys_cfg.get("track_assists", True))
    agg: Dict[int, Dict[str, Any]] = {}
    for m in accepted:
        for st in m.get("player_stats", []):
            uid = int(st["user_id"])
            ent = agg.setdefault(
                uid,
                {"name": str(st.get("user_name") or f"Player #{uid}"), "pts": 0, "gls": 0, "ast": 0},
            )
            ent["pts"] += int(st.get("total_points") or 0)
            ent["gls"] += int(st.get("goals") or 0)
            ent["ast"] += int(st.get("assists") or 0)

    potw = "N/A"
    if agg and (track_pts or track_gls or track_ast):
        best_p = max(
            agg.values(),
            key=lambda p: (p["pts"], p["gls"], p["ast"]) if track_pts else (p["gls"] + p["ast"], p["gls"], p["ast"]),
        )
        if (best_p["pts"] if track_pts else best_p["gls"] + best_p["ast"]) > 0:
            bits = []
            if track_pts:
                bits.append(f"{best_p['pts']} pts")
            if track_gls:
                bits.append(f"{best_p['gls']}G")
            if track_ast:
                bits.append(f"{best_p['ast']}A")
            potw = f"{best_p['name']} ({' | '.join(bits)})"

    top_scorer = "N/A"
    if track_gls and agg:
        mg = max(p["gls"] for p in agg.values())
        if mg > 0:
            top_scorer = f"{', '.join(p['name'] for p in agg.values() if p['gls'] == mg)} ({mg})"

    top_assister = "N/A"
    if track_ast and agg:
        ma = max(p["ast"] for p in agg.values())
        if ma > 0:
            top_assister = f"{', '.join(p['name'] for p in agg.values() if p['ast'] == ma)} ({ma})"

    extra = f" • {auto_drawn_cnt} Auto-Draw(s)" if auto_drawn_cnt else ""
    items = [
        ("MATCHES PLAYED", f"{len(accepted)}/{len(matches)}{extra}", white),
        ("TOTAL GOALS", str(total_goals), emerald),
        ("BIGGEST WIN", biggest_win, white),
        ("PLAYER OF THE WEEK", potw, gold),
        ("TOP SCORER (WEEK)", top_scorer, emerald),
        ("TOP ASSISTER (WEEK)", top_assister, blue),
    ]

    width, pad, title_h, row_h = 860, 28, 72, 48
    height = pad + title_h + len(items) * row_h + pad
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    f_title, f_sub, f_lbl, f_val = _font(26, True), _font(14), _font(13, True), _font(16, True)

    draw.text((pad, pad), f"Matchweek {matchweek} Complete!", font=f_title, fill=white)
    draw.text((pad, pad + 36), "2v2 eFootball League • Weekly Recap", font=f_sub, fill=muted)
    box_top = pad + title_h
    draw.rounded_rectangle((pad, box_top, width - pad, box_top + len(items) * row_h), radius=12, fill=card_bg, outline=border, width=1)
    for idx, (lbl, val, col) in enumerate(items):
        y0 = box_top + idx * row_h
        ym = y0 + row_h // 2
        if idx % 2 == 1:
            draw.rectangle((pad + 1, y0, width - pad - 1, y0 + row_h), fill=row_alt)
        draw.text((pad + 20, ym), lbl, font=f_lbl, fill=muted, anchor="lm")
        clean = " ".join(str(val).split())
        while len(clean) > 1 and draw.textlength(clean, font=f_val) > 520:
            clean = clean[:-2] + "…"
        draw.text((width - pad - 20, ym), clean, font=f_val, fill=col, anchor="rm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _send_group_photo(png_bytes: bytes, caption_html: str) -> Optional[int]:
    token = (settings.TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = (settings.TELEGRAM_GROUP_CHAT_ID or "0").strip()
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    boundary = f"----PELBoundary{uuid.uuid4().hex}"

    parts: List[bytes] = []
    for name, val in (
        ("chat_id", chat_id),
        ("caption", caption_html),
        ("parse_mode", "HTML"),
    ):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"recap.png\"\r\n"
        f"Content-Type: image/png\r\n\r\n".encode("utf-8")
        + png_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}

    for attempt in range(len(_RETRY_DELAYS) + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                if parsed.get("ok"):
                    return int((parsed.get("result") or {})["message_id"])
                return None
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                time.sleep(2.0)
                continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < len(_RETRY_DELAYS):
                time.sleep(_RETRY_DELAYS[attempt])
    return None


def _send_group_message(text_html: str, button_label: Optional[str] = None) -> Optional[int]:
    chat_id = int((settings.TELEGRAM_GROUP_CHAT_ID or "0").strip())
    body: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text_html,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    app_url = (settings.APP_PUBLIC_URL or "").strip()
    if button_label and app_url:
        body["reply_markup"] = {
            "inline_keyboard": [[{"text": button_label, "url": app_url}]]
        }

    ok, result, desc = call_telegram_api("sendMessage", body)
    if not ok or not isinstance(result, dict):
        logger.warning("sendMessage failed: %s", desc)
        return None
    return int(result["message_id"])


def _update_pinned_scoreboard(
    db: Session,
    t_links: str,
    t_pins: str,
    matchweek: int,
    week_matches: List[Dict[str, Any]],
) -> None:
    pinned_id = _get_pin(db, t_pins, matchweek)
    if pinned_id is None or not week_matches:
        return
    links_map = _get_links_map(db, t_links)
    new_html = _format_scoreboard(matchweek, week_matches, links_map)
    chat_id = int((settings.TELEGRAM_GROUP_CHAT_ID or "0").strip())
    ok, _, desc = call_telegram_api(
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": pinned_id,
            "text": new_html,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        },
    )
    if not ok:
        low = desc.lower()
        if "message is not modified" in low:
            return
        if "message to edit not found" in low or "message_id_invalid" in low:
            _delete_pin(db, t_pins, matchweek)


def _unpin_previous(
    db: Session, t_pins: str, exclude_mw: Optional[int] = None
) -> None:
    chat_id = int((settings.TELEGRAM_GROUP_CHAT_ID or "0").strip())
    for mw, msg_id in _get_all_pins(db, t_pins).items():
        if exclude_mw is not None and mw == exclude_mw:
            continue
        call_telegram_api(
            "unpinChatMessage", {"chat_id": chat_id, "message_id": msg_id}
        )
        _delete_pin(db, t_pins, mw)


def dispatch_event_to_telegram(
    payload: Dict[str, Any], session_factory=SessionLocal
) -> bool:
    """Process an event directly from FastAPI to Telegram Bot API using shared NeonDB state."""
    if not is_telegram_push_configured():
        return False

    event_type = str(payload.get("event") or "")
    chat_id = int((settings.TELEGRAM_GROUP_CHAT_ID or "0").strip())

    db: Session = session_factory()
    try:
        t_links, t_events, t_pins = ensure_bot_tables(db)

        if event_type == "season_reset":
            _unpin_previous(db, t_pins)
            _clear_season_state(db, t_events, t_pins)
            return True

        if event_type == "matchweek_started":
            mw = int(payload["matchweek"])
            matches = payload.get("matches") or []
            if not matches:
                return True
            if not _try_mark_announced(db, t_events, f"mw_{mw}_started"):
                _update_pinned_scoreboard(db, t_links, t_pins, mw, matches)
                return True

            _unpin_previous(db, t_pins, exclude_mw=mw)
            links_map = _get_links_map(db, t_links)
            msg_id = _send_group_message(_format_scoreboard(mw, matches, links_map))
            if msg_id is not None:
                _upsert_pin(db, t_pins, mw, msg_id)
                call_telegram_api(
                    "pinChatMessage",
                    {
                        "chat_id": chat_id,
                        "message_id": msg_id,
                        "disable_notification": True,
                    },
                )
            return True

        if event_type == "schedule_updated":
            mw = int(payload["matchweek"])
            matches = payload.get("matches") or []
            _update_pinned_scoreboard(db, t_links, t_pins, mw, matches)
            return True

        if event_type == "match_submitted":
            match = payload["match"]
            mw = int(match["matchweek"])
            week_matches = payload.get("week_matches") or []
            is_update = bool(payload.get("is_update", False))
            sub_ts = str(match.get("submitted_at") or "0")
            if _try_mark_announced(db, t_events, f"match_{match['id']}_sub_{sub_ts}"):
                links_map = _get_links_map(db, t_links)
                _send_group_message(
                    _format_submitted(match, links_map, is_update),
                    button_label="🌐 Verify Score on Web App",
                )
            _update_pinned_scoreboard(db, t_links, t_pins, mw, week_matches)
            return True

        if event_type == "match_accepted":
            match = payload["match"]
            mw = int(match["matchweek"])
            week_matches = payload.get("week_matches") or []
            sys_cfg = payload.get("settings") or {}
            is_update = bool(payload.get("is_update", False))
            ver_ts = str(match.get("verified_at") or "0")
            dedup_key = (
                f"match_{match['id']}_acc_{ver_ts}"
                if is_update
                else f"match_{match['id']}_accepted"
            )
            if _try_mark_announced(db, t_events, dedup_key):
                links_map = _get_links_map(db, t_links)
                _send_group_message(_format_accepted(match, sys_cfg, links_map, is_update))
            _update_pinned_scoreboard(db, t_links, t_pins, mw, week_matches)
            return True

        if event_type == "match_disputed":
            match = payload["match"]
            mw = int(match["matchweek"])
            week_matches = payload.get("week_matches") or []
            ver_ts = str(match.get("verified_at") or "0")
            if _try_mark_announced(db, t_events, f"match_{match['id']}_disp_{ver_ts}"):
                _send_group_message(
                    _format_disputed(match),
                    button_label="🌐 Review on Web App",
                )
            _update_pinned_scoreboard(db, t_links, t_pins, mw, week_matches)
            return True

        if event_type == "matchweek_complete":
            mw = int(payload["matchweek"])
            matches = payload.get("matches") or []
            sys_cfg = payload.get("settings") or {}
            _update_pinned_scoreboard(db, t_links, t_pins, mw, matches)
            if matches and _try_mark_announced(db, t_events, f"mw_{mw}_recap"):
                png_bytes = _render_recap_png_if_available(mw, matches, sys_cfg)
                if png_bytes is not None:
                    _send_group_photo(png_bytes, f"🏁 <b>Matchweek {mw} Complete!</b>")
                else:
                    links_map = _get_links_map(db, t_links)
                    _send_group_message(_format_recap(mw, matches, sys_cfg, links_map))
            return True

        return False
    except Exception:
        logger.exception("Error dispatching Telegram event '%s'", event_type)
        return False
    finally:
        db.close()
