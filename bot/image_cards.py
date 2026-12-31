from collections import OrderedDict
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

# Bounded in-memory PNG cache (max 12 rendered cards ~ <1 MB RAM)
_PNG_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_MAX_CACHE_ITEMS = 12

# Dark Slate + Emerald palette matching the web SPA
BG_COLOR = (15, 23, 42)          # #0f172a
CARD_BG = (30, 41, 59)           # #1e293b
ROW_ALT = (23, 33, 51)           # #172133
BORDER_COLOR = (51, 65, 85)      # #334155
TEXT_WHITE = (248, 250, 252)     # #f8fafc
TEXT_MUTED = (148, 163, 184)     # #94a3b8
ACCENT_EMERALD = (52, 211, 153)  # #34d399
ACCENT_GOLD = (251, 191, 36)     # #fbbf24
ACCENT_BLUE = (96, 165, 250)     # #60a5fa
ACCENT_ROSE = (251, 113, 133)    # #fb7185

_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)
_FONT_CANDIDATES_REG = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
)


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REG
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _cache_get(key: str) -> Optional[bytes]:
    val = _PNG_CACHE.get(key)
    if val is not None:
        _PNG_CACHE.move_to_end(key)
    return val


def _cache_set(key: str, data: bytes) -> None:
    _PNG_CACHE[key] = data
    _PNG_CACHE.move_to_end(key)
    while len(_PNG_CACHE) > _MAX_CACHE_ITEMS:
        _PNG_CACHE.popitem(last=False)


def _hash_payload(kind: str, payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return f"{kind}:{hashlib.sha256(raw).hexdigest()}"


def _to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> str:
    clean = " ".join(str(text).split())
    if draw.textlength(clean, font=font) <= max_width:
        return clean
    while len(clean) > 1 and draw.textlength(clean + "…", font=font) > max_width:
        clean = clean[:-1]
    return clean + "…"


def render_standings_png(rows: List[Dict[str, Any]]) -> bytes:
    """Render Premier League-style standings as a crisp dark-mode PNG card."""
    cache_key = _hash_payload("standings", rows)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    width = 900
    pad = 28
    title_h = 74
    col_h = 40
    row_h = 44
    footer_h = 28
    display_rows = rows if rows else []
    body_h = max(row_h, len(display_rows) * row_h)
    height = pad + title_h + col_h + body_h + footer_h + pad

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(26, bold=True)
    f_sub = _load_font(14, bold=False)
    f_hdr = _load_font(14, bold=True)
    f_row = _load_font(16, bold=False)
    f_bold = _load_font(16, bold=True)

    draw.text((pad, pad), "2v2 eFootball League — Standings", font=f_title, fill=TEXT_WHITE)
    draw.text(
        (pad, pad + 36),
        "Premier League Tie-Breakers: Pts • GD • H2H • GF",
        font=f_sub,
        fill=TEXT_MUTED,
    )

    table_top = pad + title_h
    draw.rounded_rectangle(
        (pad, table_top, width - pad, table_top + col_h + body_h),
        radius=12,
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=1,
    )
    draw.rounded_rectangle(
        (pad, table_top, width - pad, table_top + col_h),
        radius=12,
        fill=(20, 83, 45),
    )
    draw.rectangle(
        (pad, table_top + col_h - 12, width - pad, table_top + col_h),
        fill=(20, 83, 45),
    )

    cols = [
        ("#", 48, "left"),
        ("TEAM", 90, "left"),
        ("P", 430, "right"),
        ("W", 485, "right"),
        ("D", 540, "right"),
        ("L", 595, "right"),
        ("GF", 655, "right"),
        ("GA", 715, "right"),
        ("GD", 780, "right"),
        ("PTS", 852, "right"),
    ]
    for label, x, align in cols:
        anchor = "rm" if align == "right" else "lm"
        draw.text((x, table_top + col_h // 2), label, font=f_hdr, fill=ACCENT_EMERALD, anchor=anchor)

    if not display_rows:
        draw.text(
            (width // 2, table_top + col_h + row_h // 2),
            "No teams formed yet.",
            font=f_row,
            fill=TEXT_MUTED,
            anchor="mm",
        )
    else:
        for idx, r in enumerate(display_rows):
            y0 = table_top + col_h + idx * row_h
            ym = y0 + row_h // 2
            if idx % 2 == 1:
                draw.rectangle((pad + 1, y0, width - pad - 1, y0 + row_h), fill=ROW_ALT)

            pos = int(r["position"])
            pos_color = ACCENT_GOLD if pos == 1 else (ACCENT_EMERALD if pos <= 3 else TEXT_MUTED)
            draw.text((48, ym), str(pos), font=f_bold, fill=pos_color, anchor="lm")

            tname = _fit_text(draw, str(r["team_name"]), f_bold, 310)
            draw.text((90, ym), tname, font=f_bold, fill=TEXT_WHITE, anchor="lm")

            gd = int(r["goal_difference"])
            gd_str = f"{gd:+d}" if gd != 0 else "0"
            gd_color = ACCENT_EMERALD if gd > 0 else (ACCENT_ROSE if gd < 0 else TEXT_MUTED)

            vals = [
                (430, str(r["played"]), TEXT_WHITE, f_row),
                (485, str(r["won"]), TEXT_WHITE, f_row),
                (540, str(r["drawn"]), TEXT_MUTED, f_row),
                (595, str(r["lost"]), TEXT_MUTED, f_row),
                (655, str(r["goals_for"]), TEXT_MUTED, f_row),
                (715, str(r["goals_against"]), TEXT_MUTED, f_row),
                (780, gd_str, gd_color, f_bold),
                (852, str(r["points"]), ACCENT_EMERALD, f_bold),
            ]
            for x, val, color, font in vals:
                draw.text((x, ym), val, font=font, fill=color, anchor="rm")

    out = _to_png_bytes(img)
    _cache_set(cache_key, out)
    return out


def render_mvp_png(
    rows: List[Dict[str, Any]],
    tab: str = "pts",
    page: int = 0,
    page_size: int = 25,
) -> bytes:
    """Render focused leaderboard (Points/Avg, Goals/G/M, or Assists/A/M) as a PNG card."""
    cache_key = _hash_payload(f"mvp:{tab}:{page}", rows)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    if tab == "gls":
        title = "Top Goalscorers Leaderboard"
        stat_hdr, avg_hdr = "GOALS", "G/M"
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
    elif tab == "ast":
        title = "Top Assist Providers Leaderboard"
        stat_hdr, avg_hdr = "ASSISTS", "A/M"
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
    else:
        title = "MVP Points Leaderboard"
        stat_hdr, avg_hdr = "PTS", "AVG"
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

    total_pages = max(1, (len(sorted_rows) + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    chunk = sorted_rows[start : start + page_size]

    width = 900
    pad = 28
    title_h = 74
    col_h = 40
    row_h = 42
    footer_h = 28
    body_h = max(row_h, len(chunk) * row_h)
    height = pad + title_h + col_h + body_h + footer_h + pad

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(26, bold=True)
    f_sub = _load_font(14, bold=False)
    f_hdr = _load_font(14, bold=True)
    f_row = _load_font(15, bold=False)
    f_bold = _load_font(15, bold=True)

    draw.text((pad, pad), title, font=f_title, fill=TEXT_WHITE)
    page_info = f" • Page {safe_page + 1}/{total_pages}" if total_pages > 1 else ""
    draw.text(
        (pad, pad + 36),
        f"2v2 eFootball League • {len(sorted_rows)} Players{page_info}",
        font=f_sub,
        fill=TEXT_MUTED,
    )

    table_top = pad + title_h
    draw.rounded_rectangle(
        (pad, table_top, width - pad, table_top + col_h + body_h),
        radius=12,
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=1,
    )
    draw.rounded_rectangle(
        (pad, table_top, width - pad, table_top + col_h),
        radius=12,
        fill=(30, 58, 138),
    )
    draw.rectangle(
        (pad, table_top + col_h - 12, width - pad, table_top + col_h),
        fill=(30, 58, 138),
    )

    cols = [
        ("#", 48, "left"),
        ("PLAYER", 90, "left"),
        ("TEAM", 365, "left"),
        ("MP", 615, "right"),
        (stat_hdr, 740, "right"),
        (avg_hdr, 855, "right"),
    ]
    for label, x, align in cols:
        anchor = "rm" if align == "right" else "lm"
        draw.text((x, table_top + col_h // 2), label, font=f_hdr, fill=ACCENT_BLUE, anchor=anchor)

    if not chunk:
        draw.text(
            (width // 2, table_top + col_h + row_h // 2),
            "No registered players yet.",
            font=f_row,
            fill=TEXT_MUTED,
            anchor="mm",
        )
    else:
        for idx, r in enumerate(chunk):
            rank = start + idx + 1
            y0 = table_top + col_h + idx * row_h
            ym = y0 + row_h // 2
            if idx % 2 == 1:
                draw.rectangle((pad + 1, y0, width - pad - 1, y0 + row_h), fill=ROW_ALT)

            r_color = ACCENT_GOLD if rank == 1 else (ACCENT_EMERALD if rank <= 3 else TEXT_MUTED)
            draw.text((48, ym), str(rank), font=f_bold, fill=r_color, anchor="lm")

            pname = _fit_text(draw, str(r.get("name") or r.get("efootball_username") or "?"), f_bold, 260)
            tname = _fit_text(draw, str(r.get("team_name") or "Free Agent"), f_row, 200)
            draw.text((90, ym), pname, font=f_bold, fill=TEXT_WHITE, anchor="lm")
            draw.text((365, ym), tname, font=f_row, fill=TEXT_MUTED, anchor="lm")

            mp = int(r.get("matches_played", 0))
            if tab == "gls":
                main_val = str(int(r.get("goals", 0)))
                per_match = f"{(int(r.get('goals', 0)) / mp):.2f}" if mp > 0 else "0.00"
            elif tab == "ast":
                main_val = str(int(r.get("assists", 0)))
                per_match = f"{(int(r.get('assists', 0)) / mp):.2f}" if mp > 0 else "0.00"
            else:
                main_val = str(int(r.get("total_points", 0)))
                per_match = f"{float(r.get('avg_points', 0.0)):.1f}"

            vals = [
                (615, str(mp), TEXT_MUTED, f_row),
                (740, main_val, ACCENT_EMERALD, f_bold),
                (855, per_match, TEXT_WHITE, f_row),
            ]
            for x, val, color, font in vals:
                draw.text((x, ym), val, font=font, fill=color, anchor="rm")

    out = _to_png_bytes(img)
    _cache_set(cache_key, out)
    return out


def render_h2h_png(
    team1: Dict[str, Any],
    team2: Dict[str, Any],
    accepted_matches: List[Dict[str, Any]],
) -> bytes:
    """Render Head-to-Head comparison, H2H player leaders, and recent meetings PNG card."""
    t1_id = int(team1["id"])
    t2_id = int(team2["id"])
    pair_matches = [
        m
        for m in accepted_matches
        if {int(m["home_team_id"]), int(m["away_team_id"])} == {t1_id, t2_id}
        and m.get("status") == "accepted"
    ]
    pair_matches.sort(key=lambda m: (int(m.get("matchweek", 0)), int(m.get("id", 0))))

    cache_key = _hash_payload(f"h2h:{t1_id}:{t2_id}", pair_matches)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    t1_wins = t2_wins = draws = t1_gf = t2_gf = 0
    agg_players: Dict[int, Dict[str, Any]] = {}

    for m in pair_matches:
        hs = int(m.get("home_score") or 0)
        as_ = int(m.get("away_score") or 0)
        g1, g2 = (hs, as_) if int(m["home_team_id"]) == t1_id else (as_, hs)
        t1_gf += g1
        t2_gf += g2
        if g1 > g2:
            t1_wins += 1
        elif g2 > g1:
            t2_wins += 1
        else:
            draws += 1

        for st in m.get("player_stats", []):
            uid = int(st["user_id"])
            ent = agg_players.setdefault(
                uid,
                {
                    "name": str(st.get("user_name") or f"Player #{uid}"),
                    "pts": 0,
                    "gls": 0,
                    "ast": 0,
                },
            )
            ent["pts"] += int(st.get("total_points") or 0)
            ent["gls"] += int(st.get("goals") or 0)
            ent["ast"] += int(st.get("assists") or 0)

    def _leader_str(stat_key: str, suffix: str = "") -> str:
        if not agg_players:
            return "N/A"
        mx = max(p[stat_key] for p in agg_players.values())
        if mx <= 0:
            return "N/A"
        names = ", ".join(p["name"] for p in agg_players.values() if p[stat_key] == mx)
        return f"{names} ({mx}{suffix})"

    h2h_leaders = [
        ("HIGHEST SCORER", _leader_str("gls"), ACCENT_EMERALD),
        ("HIGHEST ASSISTER", _leader_str("ast"), ACCENT_BLUE),
        ("HIGHEST POINTS", _leader_str("pts", " pts"), ACCENT_GOLD),
    ]

    recent = pair_matches[-5:]
    width = 860
    pad = 28
    banner_h = 158
    row_h = 42
    hdr_h = 38
    leaders_body_h = len(h2h_leaders) * row_h
    list_body_h = max(row_h, len(recent) * row_h)
    height = (
        pad
        + banner_h
        + 16
        + hdr_h
        + leaders_body_h
        + 16
        + hdr_h
        + list_body_h
        + pad
    )

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(24, bold=True)
    f_sub = _load_font(14, bold=False)
    f_big = _load_font(28, bold=True)
    f_hdr = _load_font(13, bold=True)
    f_row = _load_font(15, bold=False)
    f_bold = _load_font(15, bold=True)

    # Top Summary Card
    draw.rounded_rectangle(
        (pad, pad, width - pad, pad + banner_h),
        radius=14,
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=1,
    )
    draw.text(
        (width // 2, pad + 24),
        f"HEAD-TO-HEAD • {len(pair_matches)} PLAYED",
        font=f_hdr,
        fill=ACCENT_EMERALD,
        anchor="mm",
    )

    t1_disp = _fit_text(draw, str(team1["name"]), f_title, 290)
    t2_disp = _fit_text(draw, str(team2["name"]), f_title, 290)
    draw.text((pad + 28, pad + 64), t1_disp, font=f_title, fill=TEXT_WHITE, anchor="lm")
    draw.text((width // 2, pad + 64), "VS", font=f_hdr, fill=TEXT_MUTED, anchor="mm")
    draw.text((width - pad - 28, pad + 64), t2_disp, font=f_title, fill=TEXT_WHITE, anchor="rm")

    draw.text(
        (width // 2, pad + 114),
        f"{t1_wins} W   •   {draws} D   •   {t2_wins} W",
        font=f_big,
        fill=ACCENT_GOLD,
        anchor="mm",
    )
    draw.text(
        (width // 2, pad + 142),
        f"Goals: {t1_gf} — {t2_gf}",
        font=f_sub,
        fill=TEXT_MUTED,
        anchor="mm",
    )

    # H2H Player Leaders Card
    leaders_top = pad + banner_h + 16
    draw.rounded_rectangle(
        (pad, leaders_top, width - pad, leaders_top + hdr_h + leaders_body_h),
        radius=12,
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=1,
    )
    draw.text(
        (pad + 20, leaders_top + hdr_h // 2),
        "H2H PLAYER LEADERS",
        font=f_hdr,
        fill=TEXT_MUTED,
        anchor="lm",
    )
    for idx, (lbl, val, col) in enumerate(h2h_leaders):
        y0 = leaders_top + hdr_h + idx * row_h
        ym = y0 + row_h // 2
        if idx % 2 == 1:
            draw.rectangle((pad + 1, y0, width - pad - 1, y0 + row_h), fill=ROW_ALT)
        draw.text((pad + 20, ym), lbl, font=f_hdr, fill=TEXT_MUTED, anchor="lm")
        draw.text(
            (width - pad - 20, ym),
            _fit_text(draw, val, f_bold, 500),
            font=f_bold,
            fill=col,
            anchor="rm",
        )

    # Recent Meetings Table
    list_top = leaders_top + hdr_h + leaders_body_h + 16
    draw.rounded_rectangle(
        (pad, list_top, width - pad, list_top + hdr_h + list_body_h),
        radius=12,
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=1,
    )
    draw.text(
        (pad + 20, list_top + hdr_h // 2),
        "RECENT MEETINGS",
        font=f_hdr,
        fill=TEXT_MUTED,
        anchor="lm",
    )

    if not recent:
        draw.text(
            (width // 2, list_top + hdr_h + row_h // 2),
            "No official completed matches between these teams yet.",
            font=f_row,
            fill=TEXT_MUTED,
            anchor="mm",
        )
    else:
        for idx, m in enumerate(recent):
            y0 = list_top + hdr_h + idx * row_h
            ym = y0 + row_h // 2
            if idx % 2 == 1:
                draw.rectangle((pad + 1, y0, width - pad - 1, y0 + row_h), fill=ROW_ALT)

            mw = f"MW {m.get('matchweek', '?')}"
            ht = _fit_text(draw, str(m.get("home_team_name", "")), f_bold, 250)
            at = _fit_text(draw, str(m.get("away_team_name", "")), f_bold, 250)
            scr = f"{m.get('home_score', 0)} - {m.get('away_score', 0)}"

            draw.text((pad + 20, ym), mw, font=f_sub, fill=TEXT_MUTED, anchor="lm")
            draw.text((385, ym), ht, font=f_bold, fill=TEXT_WHITE, anchor="rm")
            draw.text((430, ym), scr, font=f_bold, fill=ACCENT_EMERALD, anchor="mm")
            draw.text((475, ym), at, font=f_bold, fill=TEXT_WHITE, anchor="lm")

    out = _to_png_bytes(img)
    _cache_set(cache_key, out)
    return out


def render_my_png(
    matchweek: int,
    my_matches: List[Dict[str, Any]],
    app_user_id: int,
    deadline_formatter: Any,
) -> bytes:
    """Render `/my` current matchweek fixtures as a clean dark-mode PNG card."""
    cache_key = _hash_payload(f"my:{matchweek}:{app_user_id}", my_matches)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    width = 860
    pad = 28
    title_h = 68
    card_h = 104
    gap = 14
    body_h = max(84, len(my_matches) * card_h + max(0, len(my_matches) - 1) * gap)
    height = pad + title_h + body_h + pad

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(26, bold=True)
    f_sub = _load_font(14, bold=False)
    f_bold = _load_font(17, bold=True)
    f_row = _load_font(14, bold=False)
    f_badge = _load_font(14, bold=True)

    draw.text(
        (pad, pad),
        f"Your Matchweek {matchweek} Fixture(s)",
        font=f_title,
        fill=TEXT_WHITE,
    )
    draw.text(
        (pad, pad + 36),
        "2v2 eFootball League • Personal Schedule",
        font=f_sub,
        fill=TEXT_MUTED,
    )

    top = pad + title_h
    if not my_matches:
        draw.rounded_rectangle(
            (pad, top, width - pad, top + 84),
            radius=12,
            fill=CARD_BG,
            outline=BORDER_COLOR,
            width=1,
        )
        draw.text(
            (width // 2, top + 42),
            f"No scheduled fixtures in Matchweek {matchweek}.",
            font=f_row,
            fill=TEXT_MUTED,
            anchor="mm",
        )
    else:
        for idx, m in enumerate(my_matches):
            y0 = top + idx * (card_h + gap)
            draw.rounded_rectangle(
                (pad, y0, width - pad, y0 + card_h),
                radius=12,
                fill=CARD_BG,
                outline=BORDER_COLOR,
                width=1,
            )
            home_ids = {int(p["id"]) for p in m.get("home_players", []) if "id" in p}
            is_home = app_user_id in home_ids
            side = "HOME" if is_home else "AWAY"
            side_col = ACCENT_EMERALD if is_home else ACCENT_BLUE
            opp_name = str(m["away_team_name"] if is_home else m["home_team_name"])

            st = str(m.get("status", "pending")).lower()
            hs, as_ = m.get("home_score"), m.get("away_score")
            if st == "accepted":
                st_text, st_col = f"ACCEPTED  {hs} - {as_}", ACCENT_EMERALD
            elif st == "submitted":
                st_text, st_col = f"VERIFY  {hs} - {as_}", ACCENT_GOLD
            elif st == "disputed":
                st_text, st_col = f"DISPUTED  {hs} - {as_}", ACCENT_ROSE
            elif st == "auto_drawn":
                st_text, st_col = "AUTO-DRAW  0 - 0", TEXT_MUTED
            else:
                st_text, st_col = "PENDING", ACCENT_GOLD

            draw.text((pad + 18, y0 + 24), side, font=f_badge, fill=side_col, anchor="lm")
            opp_disp = _fit_text(draw, f"vs  {opp_name}", f_bold, 440)
            draw.text((pad + 86, y0 + 24), opp_disp, font=f_bold, fill=TEXT_WHITE, anchor="lm")
            draw.text((width - pad - 18, y0 + 24), st_text, font=f_badge, fill=st_col, anchor="rm")

            opp_players = m.get("away_players", []) if is_home else m.get("home_players", [])
            opp_str = " & ".join(
                f"{p.get('name') or 'Player'} (@{p.get('efootball_username') or ''})"
                for p in opp_players
            )
            draw.text(
                (pad + 18, y0 + 54),
                _fit_text(draw, f"Opponents: {opp_str}", f_row, width - 2 * pad - 36),
                font=f_row,
                fill=TEXT_WHITE,
                anchor="lm",
            )
            dl_str = deadline_formatter(m.get("deadline"))
            draw.text(
                (pad + 18, y0 + 80),
                f"Deadline: {dl_str}",
                font=f_sub,
                fill=TEXT_MUTED,
                anchor="lm",
            )

    out = _to_png_bytes(img)
    _cache_set(cache_key, out)
    return out


def render_recap_png(
    matchweek: int,
    matches: List[Dict[str, Any]],
    settings: Dict[str, Any],
) -> bytes:
    """
    Render the Matchweek Recap PNG card with:
    Matches Played, Total Goals, Biggest Win, Player of the Week (pts | G | A),
    Top Scorer (Week), and Top Assister (Week).
    """
    cache_key = _hash_payload(f"recap:{matchweek}", {"matches": matches, "settings": settings})
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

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
        biggest_win_str = (
            f"{best_m.get('home_team_name', 'Home')} "
            f"{best_m.get('home_score', 0)} - {best_m.get('away_score', 0)} "
            f"{best_m.get('away_team_name', 'Away')}"
        )
    else:
        biggest_win_str = "No decisive wins (all drawn)"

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
                    "name": str(st.get("user_name") or f"Player #{uid}"),
                    "pts": 0,
                    "gls": 0,
                    "ast": 0,
                },
            )
            entry["pts"] += int(st.get("total_points") or 0)
            entry["gls"] += int(st.get("goals") or 0)
            entry["ast"] += int(st.get("assists") or 0)

    potw_str = "N/A"
    if agg_players and (track_pts or track_gls or track_ast):
        def _potw_key(p: Dict[str, Any]) -> Tuple[int, int, int]:
            return (p["pts"], p["gls"], p["ast"]) if track_pts else (p["gls"] + p["ast"], p["gls"], p["ast"])
        best_p = max(agg_players.values(), key=_potw_key)
        if _potw_key(best_p)[0] > 0:
            bits = []
            if track_pts:
                bits.append(f"{best_p['pts']} pts")
            if track_gls:
                bits.append(f"{best_p['gls']}G")
            if track_ast:
                bits.append(f"{best_p['ast']}A")
            potw_str = f"{best_p['name']} ({' | '.join(bits)})"

    top_scorer_str = "N/A"
    if track_gls and agg_players:
        max_g = max(p["gls"] for p in agg_players.values())
        if max_g > 0:
            names = ", ".join(p["name"] for p in agg_players.values() if p["gls"] == max_g)
            top_scorer_str = f"{names} ({max_g})"

    top_assist_str = "N/A"
    if track_ast and agg_players:
        max_a = max(p["ast"] for p in agg_players.values())
        if max_a > 0:
            names = ", ".join(p["name"] for p in agg_players.values() if p["ast"] == max_a)
            top_assist_str = f"{names} ({max_a})"

    extra = f" • {auto_drawn_cnt} Auto-Draw(s)" if auto_drawn_cnt else ""
    items = [
        ("MATCHES PLAYED", f"{len(accepted)}/{len(matches)}{extra}", TEXT_WHITE),
        ("TOTAL GOALS", str(total_goals), ACCENT_EMERALD),
        ("BIGGEST WIN", biggest_win_str, TEXT_WHITE),
        ("PLAYER OF THE WEEK", potw_str, ACCENT_GOLD),
        ("TOP SCORER (WEEK)", top_scorer_str, ACCENT_EMERALD),
        ("TOP ASSISTER (WEEK)", top_assist_str, ACCENT_BLUE),
    ]

    width = 860
    pad = 28
    title_h = 72
    row_h = 48
    height = pad + title_h + len(items) * row_h + pad

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(26, bold=True)
    f_sub = _load_font(14, bold=False)
    f_lbl = _load_font(13, bold=True)
    f_val = _load_font(16, bold=True)

    draw.text((pad, pad), f"Matchweek {matchweek} Complete!", font=f_title, fill=TEXT_WHITE)
    draw.text((pad, pad + 36), "2v2 eFootball League • Weekly Recap", font=f_sub, fill=TEXT_MUTED)

    box_top = pad + title_h
    draw.rounded_rectangle(
        (pad, box_top, width - pad, box_top + len(items) * row_h),
        radius=12,
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=1,
    )
    for idx, (lbl, val, val_col) in enumerate(items):
        y0 = box_top + idx * row_h
        ym = y0 + row_h // 2
        if idx % 2 == 1:
            draw.rectangle((pad + 1, y0, width - pad - 1, y0 + row_h), fill=ROW_ALT)
        draw.text((pad + 20, ym), lbl, font=f_lbl, fill=TEXT_MUTED, anchor="lm")
        val_disp = _fit_text(draw, val, f_val, 520)
        draw.text((width - pad - 20, ym), val_disp, font=f_val, fill=val_col, anchor="rm")

    out = _to_png_bytes(img)
    _cache_set(cache_key, out)
    return out
