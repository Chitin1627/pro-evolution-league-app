from datetime import datetime, timezone
import html
from typing import Any, Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import IST
from bot.db import PlayerLink

STATUS_ICONS = {
    "pending": "⏳",
    "submitted": "📝",
    "accepted": "✅",
    "disputed": "⚠️",
    "auto_drawn": "⚖️",
}


def _trunc(text: str, width: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= width:
        return clean
    if width <= 1:
        return clean[:width]
    return clean[: width - 1] + "…"


def parse_utc_iso(iso_str: Optional[str]) -> Optional[datetime]:
    if not iso_str:
        return None
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_ist_deadline(iso_str: Optional[str]) -> str:
    dt = parse_utc_iso(iso_str)
    if dt is None:
        return "TBD"
    ist_dt = dt.astimezone(IST)
    return ist_dt.strftime("%a, %d %b • %I:%M %p IST")


def mention_player(
    player: Dict[str, Any],
    links_map: Dict[int, PlayerLink],
    show_efootball: bool = False,
) -> str:
    uid = int(player.get("id") or player.get("user_id") or 0)
    raw_name = player.get("name") or player.get("user_name") or f"Player #{uid}"
    esc_name = html.escape(raw_name)
    ef_user = player.get("efootball_username") or ""
    link = links_map.get(uid)
    if link is not None:
        base = f'<a href="tg://user?id={link.telegram_user_id}">{esc_name}</a>'
    else:
        base = esc_name

    if show_efootball and ef_user:
        return f"{base} (<code>@{html.escape(ef_user)}</code>)"
    return base


def build_url_keyboard(label: str, url: str) -> Optional[InlineKeyboardMarkup]:
    clean = (url or "").strip()
    if not clean:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(text=label, url=clean)]])


def format_standings_table(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "🏆 <b>League Standings</b>\n\n<i>No teams formed yet.</i>"

    lines = [
        "#  Team          P  W  D  L  GD Pts",
        "───────────────────────────────────",
    ]
    for r in rows:
        pos = int(r["position"])
        tname = _trunc(str(r["team_name"]), 12)
        p = int(r["played"])
        w = int(r["won"])
        d = int(r["drawn"])
        l = int(r["lost"])
        gd = int(r["goal_difference"])
        pts = int(r["points"])
        gd_str = f"{gd:+d}" if gd != 0 else "0"
        lines.append(
            f"{pos:<2} {tname:<12} {p:>2} {w:>2} {d:>2} {l:>2} {gd_str:>3} {pts:>3}"
        )

    table_block = html.escape("\n".join(lines))
    return f"🏆 <b>League Standings</b>\n<pre>{table_block}</pre>"


def format_mvp_card(
    rows: List[Dict[str, Any]],
    settings: Dict[str, Any],
    tab: str = "pts",
    page: int = 0,
    page_size: int = 25,
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    track_pts = bool(settings.get("track_points", True))
    track_gls = bool(settings.get("track_goals", True))
    track_ast = bool(settings.get("track_assists", True))

    enabled_tabs: List[Tuple[str, str]] = []
    if track_pts:
        enabled_tabs.append(("pts", "🏆 Points"))
    if track_gls:
        enabled_tabs.append(("gls", "⚽ Goals"))
    if track_ast:
        enabled_tabs.append(("ast", "🎯 Assists"))

    if not enabled_tabs:
        return (
            "📊 <b>Player Leaderboard</b>\n\n"
            "<i>Individual player stat tracking is disabled for this season.</i>",
            None,
        )

    enabled_keys = {k for k, _ in enabled_tabs}
    if tab not in enabled_keys:
        disabled_names = {"pts": "Points", "gls": "Goals", "ast": "Assists"}
        buttons = [
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"mvp:{key}:0",
                )
                for key, label in enabled_tabs
            ]
        ]
        return (
            f"📊 <b>Player Leaderboard</b>\n\n"
            f"<i>{disabled_names.get(tab, 'Requested')} tracking is currently disabled by the Administrator.</i>",
            InlineKeyboardMarkup(buttons),
        )

    if not rows:
        return "📊 <b>Player Leaderboard</b>\n\n<i>No registered players yet.</i>", None

    if tab == "gls":
        title = "⚽ <b>Top Goalscorers</b>"
        sorted_rows = sorted(
            rows,
            key=lambda r: (
                int(r.get("goals", 0)),
                int(r.get("assists", 0)),
                int(r.get("total_points", 0)),
                -int(r.get("user_id", 0)),
            ),
            reverse=True,
        )
        header = "#  Player        MP  Gls  Ast"
        sep = "─────────────────────────────"
    elif tab == "ast":
        title = "🎯 <b>Top Assist Providers</b>"
        sorted_rows = sorted(
            rows,
            key=lambda r: (
                int(r.get("assists", 0)),
                int(r.get("goals", 0)),
                int(r.get("total_points", 0)),
                -int(r.get("user_id", 0)),
            ),
            reverse=True,
        )
        header = "#  Player        MP  Ast  Gls"
        sep = "─────────────────────────────"
    else:
        title = "🌟 <b>MVP Points Leaderboard</b>"
        sorted_rows = sorted(
            rows,
            key=lambda r: (
                int(r.get("total_points", 0)),
                float(r.get("avg_points", 0.0)),
                int(r.get("goals", 0)),
                int(r.get("assists", 0)),
                -int(r.get("user_id", 0)),
            ),
            reverse=True,
        )
        header = "#  Player        MP   Pts    Avg"
        sep = "────────────────────────────────"

    total_pages = max(1, (len(sorted_rows) + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    chunk = sorted_rows[start : start + page_size]

    lines = [header, sep]
    for idx, r in enumerate(chunk, start=start + 1):
        pname = _trunc(str(r.get("name") or r.get("efootball_username") or "?"), 12)
        mp = int(r.get("matches_played", 0))
        pts = int(r.get("total_points", 0))
        gls = int(r.get("goals", 0))
        ast = int(r.get("assists", 0))
        avg = float(r.get("avg_points", 0.0))

        if tab == "gls":
            lines.append(f"{idx:<2} {pname:<12} {mp:>3} {gls:>4} {ast:>4}")
        elif tab == "ast":
            lines.append(f"{idx:<2} {pname:<12} {mp:>3} {ast:>4} {gls:>4}")
        else:
            lines.append(f"{idx:<2} {pname:<12} {mp:>3} {pts:>5} {avg:>6.1f}")

    kb_rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"• {label} •" if key == tab else label,
                callback_data=f"mvp:{key}:0",
            )
            for key, label in enabled_tabs
        ]
    ]
    if total_pages > 1:
        nav_row: List[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(
                InlineKeyboardButton("◀ Prev", callback_data=f"mvp:{tab}:{safe_page - 1}")
            )
        nav_row.append(
            InlineKeyboardButton(
                f"{safe_page + 1}/{total_pages}", callback_data="mvp:noop:0"
            )
        )
        if safe_page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton("Next ▶", callback_data=f"mvp:{tab}:{safe_page + 1}")
            )
        kb_rows.append(nav_row)

    table_block = html.escape("\n".join(lines))
    return f"{title}\n<pre>{table_block}</pre>", InlineKeyboardMarkup(kb_rows)


def _format_fixture_status_badge(match: Dict[str, Any]) -> str:
    st = str(match.get("status", "pending"))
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


def format_matchweek_scoreboard(
    matchweek: int,
    matches: List[Dict[str, Any]],
    links_map: Dict[int, PlayerLink],
) -> str:
    if not matches:
        return f"📅 <b>Matchweek {matchweek} Fixtures</b>\n\n<i>No fixtures scheduled.</i>"

    deadlines = [m.get("deadline") for m in matches if m.get("deadline")]
    dl_text = format_ist_deadline(deadlines[0]) if deadlines else "TBD"

    done_count = sum(
        1 for m in matches if m.get("status") in ("accepted", "auto_drawn")
    )
    header = (
        f"📅 <b>Matchweek {matchweek} — Live Scoreboard</b> ({done_count}/{len(matches)} Complete)\n"
        f"⏰ <b>Cutoff:</b> {html.escape(dl_text)}\n"
    )

    blocks: List[str] = [header]
    for idx, m in enumerate(matches, start=1):
        ht = html.escape(str(m.get("home_team_name", "Home")))
        at = html.escape(str(m.get("away_team_name", "Away")))
        badge = _format_fixture_status_badge(m)
        hp = " &amp; ".join(
            mention_player(p, links_map) for p in m.get("home_players", [])
        )
        ap = " &amp; ".join(
            mention_player(p, links_map) for p in m.get("away_players", [])
        )
        blocks.append(
            f"{idx}. <b>{ht}</b> {badge} <b>{at}</b>\n"
            f"   🏠 {hp}\n"
            f"   ✈️ {ap}"
        )

    return "\n\n".join(blocks)


def format_match_submitted(
    match: Dict[str, Any],
    links_map: Dict[int, PlayerLink],
    is_update: bool = False,
) -> str:
    prefix = "🔄 <b>Updated Score Submission</b>" if is_update else "📝 <b>Match Score Submitted</b>"
    mw = match.get("matchweek", "?")
    ht = html.escape(str(match.get("home_team_name", "Home")))
    at = html.escape(str(match.get("away_team_name", "Away")))
    hs = match.get("home_score", 0)
    as_ = match.get("away_score", 0)
    away_tags = ", ".join(
        mention_player(p, links_map, show_efootball=True)
        for p in match.get("away_players", [])
    )
    return (
        f"{prefix} • <i>Matchweek {mw}</i>\n"
        f"<blockquote>🏟 <b>{ht}</b>  <code>{hs} - {as_}</code>  <b>{at}</b></blockquote>\n"
        f"👉 <b>Verify ({away_tags}):</b> Accept or dispute this score on the Web App."
    )


def format_match_accepted(
    match: Dict[str, Any],
    settings: Dict[str, Any],
    links_map: Dict[int, PlayerLink],
    is_update: bool = False,
) -> str:
    st = str(match.get("status", "accepted"))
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

    track_pts = bool(settings.get("track_points", True))
    track_gls = bool(settings.get("track_goals", True))
    track_ast = bool(settings.get("track_assists", True))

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
                p_tag = mention_player(ps, links_map)
                stat_lines.append(f"• {p_tag} — {' • '.join(parts)}")

    body = (
        f"{prefix} • <i>Matchweek {mw}</i>\n"
        f"<blockquote>🏟 <b>{ht}</b>  <code>{hs} - {as_}</code>  <b>{at}</b></blockquote>"
    )
    if stat_lines:
        body += "\n<b>Player Stats</b>\n" + "\n".join(stat_lines)
    return body


def format_match_disputed(
    match: Dict[str, Any],
    links_map: Dict[int, PlayerLink],
) -> str:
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


def format_my_fixtures(
    matchweek: int,
    matches: List[Dict[str, Any]],
    app_user_id: int,
    links_map: Dict[int, PlayerLink],
) -> str:
    my_matches: List[Dict[str, Any]] = []
    for m in matches:
        pids = {
            int(p["id"])
            for p in (m.get("home_players", []) + m.get("away_players", []))
            if "id" in p
        }
        if app_user_id in pids:
            my_matches.append(m)

    if not my_matches:
        return f"📅 <b>Matchweek {matchweek}</b>\n\n<i>You have no scheduled fixtures in Matchweek {matchweek}.</i>"

    blocks = [f"🎮 <b>Your Matchweek {matchweek} Fixture(s)</b>"]
    for m in my_matches:
        home_ids = {int(p["id"]) for p in m.get("home_players", []) if "id" in p}
        is_home = app_user_id in home_ids
        opp_team = html.escape(
            str(m["away_team_name"] if is_home else m["home_team_name"])
        )
        opp_players = m.get("away_players", []) if is_home else m.get("home_players", [])
        opp_names = " &amp; ".join(
            f"{html.escape(str(p.get('name') or 'Player'))}"
            + (
                f" (<code>@{html.escape(str(p['efootball_username']))}</code>)"
                if p.get("efootball_username")
                else ""
            )
            for p in opp_players
        )
        side = "🏠 Home" if is_home else "✈️ Away"
        badge = _format_fixture_status_badge(m)
        dl = html.escape(format_ist_deadline(m.get("deadline")))
        blocks.append(
            f"{side} vs <b>{opp_team}</b> — {badge}\n"
            f"👥 Opponents: {opp_names}\n"
            f"⏰ Deadline: {dl}"
        )

    return "\n\n".join(blocks)


def format_h2h_card(
    team1: Dict[str, Any],
    team2: Dict[str, Any],
    accepted_matches: List[Dict[Dict[str, Any], Any]] | List[Dict[str, Any]],
) -> str:
    t1_id = int(team1["id"])
    t2_id = int(team2["id"])
    t1_name = html.escape(str(team1["name"]))
    t2_name = html.escape(str(team2["name"]))

    pair_matches = [
        m
        for m in accepted_matches
        if {int(m["home_team_id"]), int(m["away_team_id"])} == {t1_id, t2_id}
        and m.get("status") == "accepted"
    ]
    pair_matches.sort(key=lambda m: (int(m.get("matchweek", 0)), int(m.get("id", 0))))

    if not pair_matches:
        return (
            f"⚔️ <b>Head-to-Head</b>\n"
            f"<blockquote><b>{t1_name}</b>  vs  <b>{t2_name}</b>\n\n"
            f"<i>No official completed matches between these teams yet.</i></blockquote>"
        )

    t1_wins = t2_wins = draws = t1_gf = t2_gf = 0
    for m in pair_matches:
        hs = int(m.get("home_score") or 0)
        as_ = int(m.get("away_score") or 0)
        if int(m["home_team_id"]) == t1_id:
            g1, g2 = hs, as_
        else:
            g1, g2 = as_, hs
        t1_gf += g1
        t2_gf += g2
        if g1 > g2:
            t1_wins += 1
        elif g2 > g1:
            t2_wins += 1
        else:
            draws += 1

    table_lines = [
        "MW   Home         Scr  Away",
        "─────────────────────────────────────",
    ]
    for m in pair_matches[-5:]:
        mw_str = f"W{int(m.get('matchweek') or 0):<2}"
        ht_s = _trunc(str(m.get("home_team_name", "")), 11)
        at_s = _trunc(str(m.get("away_team_name", "")), 11)
        scr = f"{int(m.get('home_score') or 0)}-{int(m.get('away_score') or 0)}"
        table_lines.append(f"{mw_str:<4} {ht_s:<11} {scr:^5} {at_s:<11}")

    table_html = html.escape("\n".join(table_lines))
    return (
        f"⚔️ <b>Head-to-Head</b> • <i>{len(pair_matches)} Played</i>\n"
        f"<blockquote><b>{t1_name}</b>  vs  <b>{t2_name}</b>\n"
        f"🏆 Wins: <b>{t1_wins}</b> — <b>{t2_wins}</b>  •  🤝 Draws: <b>{draws}</b>\n"
        f"⚽ Goals: <b>{t1_gf}</b> — <b>{t2_gf}</b></blockquote>\n"
        f"<b>Recent Meetings</b>\n"
        f"<pre>{table_html}</pre>"
    )


def format_matchweek_recap(
    matchweek: int,
    matches: List[Dict[str, Any]],
    settings: Dict[str, Any],
    links_map: Dict[int, PlayerLink],
) -> str:
    accepted = [m for m in matches if m.get("status") == "accepted"]
    auto_drawn_cnt = sum(1 for m in matches if m.get("status") == "auto_drawn")
    total_goals = sum(
        int(m.get("home_score") or 0) + int(m.get("away_score") or 0) for m in accepted
    )

    # 1. Biggest Win (strictly margin > 0, tie-broken by total goals in match)
    decisive = [
        m
        for m in accepted
        if abs(int(m.get("home_score") or 0) - int(m.get("away_score") or 0)) > 0
    ]
    if decisive:
        best_match = max(
            decisive,
            key=lambda m: (
                abs(int(m.get("home_score") or 0) - int(m.get("away_score") or 0)),
                int(m.get("home_score") or 0) + int(m.get("away_score") or 0),
            ),
        )
        hs = int(best_match.get("home_score") or 0)
        as_ = int(best_match.get("away_score") or 0)
        ht = html.escape(str(best_match.get("home_team_name", "Home")))
        at = html.escape(str(best_match.get("away_team_name", "Away")))
        biggest_win_str = f"<b>{ht}</b> <code>{hs} - {as_}</code> <b>{at}</b>"
    else:
        biggest_win_str = "<i>No decisive wins (all matches drawn)</i>"

    # 2. Player of the Week (aggregate across accepted matches in this matchweek, strictly > 0)
    track_pts = bool(settings.get("track_points", True))
    track_gls = bool(settings.get("track_goals", True))
    track_ast = bool(settings.get("track_assists", True))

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
            p_mention = mention_player(best_p, links_map)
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
                mention_player(p, links_map)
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
                mention_player(p, links_map)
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


def format_deadline_reminder(
    matchweek: int,
    window_label: str,
    deadline_iso: str,
    matches: List[Dict[str, Any]],
    links_map: Dict[int, PlayerLink],
) -> Optional[str]:
    pending_matches = [m for m in matches if m.get("status") == "pending"]
    submitted_matches = [m for m in matches if m.get("status") == "submitted"]

    if not pending_matches and not submitted_matches:
        return None

    dl_str = html.escape(format_ist_deadline(deadline_iso))
    sections: List[str] = [
        f"⏰ <b>Matchweek {matchweek} Deadline Reminder ({html.escape(window_label)} Left!)</b>\n"
        f"🗓 <b>Cutoff:</b> {dl_str}"
    ]

    if pending_matches:
        p_lines = ["<b>⏳ Unplayed Matches (0-0 Auto-Draw at Cutoff):</b>"]
        for m in pending_matches:
            ht = html.escape(str(m.get("home_team_name", "Home")))
            at = html.escape(str(m.get("away_team_name", "Away")))
            players = m.get("home_players", []) + m.get("away_players", [])
            tags = ", ".join(mention_player(p, links_map) for p in players)
            p_lines.append(f"• <b>{ht}</b> vs <b>{at}</b> — {tags}")
        sections.append("\n".join(p_lines))

    if submitted_matches:
        s_lines = ["<b>📝 Submitted Scores Awaiting Away Verification:</b>"]
        for m in submitted_matches:
            ht = html.escape(str(m.get("home_team_name", "Home")))
            at = html.escape(str(m.get("away_team_name", "Away")))
            hs = m.get("home_score", 0)
            as_ = m.get("away_score", 0)
            away_tags = ", ".join(
                mention_player(p, links_map) for p in m.get("away_players", [])
            )
            s_lines.append(
                f"• <b>{ht}</b> <code>{hs}-{as_}</code> <b>{at}</b> — Verify: {away_tags}"
            )
        sections.append("\n".join(s_lines))

    return "\n\n".join(sections)
