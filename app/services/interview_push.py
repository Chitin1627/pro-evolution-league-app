"""Self-contained post-match player interview dispatcher (Render -> Commentary Bot + StateDB).

Uses only stdlib (`urllib.request`) + `sqlalchemy` + `psycopg2` (already in root `requirements.txt`),
with zero imports from `commentary_bot/` so the Render Dockerfile stays untouched.
"""

from datetime import datetime, timezone
import hashlib
import html
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request

from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import SessionLocal
from app.models import Match, MatchStat, MatchStatus, Season, SeasonPlayer, Team, User
from app.services.standings import COUNTED_MATCH_STATUSES, calculate_standings

logger = logging.getLogger(__name__)

_RETRY_DELAYS = (1.0, 3.0, 8.0)

QUESTION_MODELS: Tuple[Tuple[str, float], ...] = (
    ("gemini-3.8-flash", 0.85),
    ("gemini-3.6-flash", 0.85),
    ("gemini-3.5-flash-lite", 0.80),
)

QUESTION_SYSTEM_PROMPT = (
    "You are the official press officer and chief instigator for a competitive 2v2 eFootball league "
    "hosted in a Telegram group. Given the verified match dossier JSON, write exactly 3 sharp, "
    "banter-heavy interview questions — one for each entry in `assigned_questions`, in the exact "
    "same order (question_index 1, 2, 3).\n\n"
    "### Tone & Conciseness\n"
    "- Post-match Premier League press conference meets football Twitter banter: witty, observant, slightly provocative, grounded in real data.\n"
    "- Keep EVERY question concise: 1–2 short, punchy sentences max (~25–35 words). Players reply on Telegram — no long-winded setups.\n"
    "- Never ask generic clichés ('How do you feel about the win?', 'What are your thoughts?').\n"
    "- Do NOT generate rapid-fire questions or 'tag someone' prompts.\n"
    "- No numbering prefixes, no markdown, no HTML tags, no emojis.\n\n"
    "### Question Categories (pick the sharpest fit per responder from the data)\n"
    "1. Post-Match Touchline (Result-Driven): thrashings, thrillers, shock upsets, defensive collapses, comebacks.\n"
    "2. 2v2 Dressing Room & Chemistry: subtle carry accusations (big points gap between partners), playmaker vs. finisher debates, blame for conceded goals.\n"
    "3. Stat-Driven 'Gotcha': cardio merchants (high points, 0G/0A), pure poachers (high goals, ~0 assists), sudden point drops vs. season average, droughts.\n"
    "4. Tactical & eFootball Gameplay Banter: playful excuse-bait (scripting, lag, cursor switching, parking the bus, through-ball spam) — NEVER invent fake in-game telemetry.\n"
    "5. Head-to-Head & Rivalry History: losing streaks against this duo, revenge arcs, living rent-free across matchweeks or seasons.\n"
    "6. Season & League Narratives: title race pressure, wooden spoon (last place) avoidance, dark horses, veterans vs. newcomers (`is_newcomer`).\n"
    "7. Milestone & Award Watch: individual leaderboard races (MVP points, Golden Boot goals, Playmaker assists) using `leaderboard_watch` ranks & gaps to #1.\n\n"
    "### Strict Output Constraints\n"
    "- Only reference stats, scores, ranks, and names explicitly present in `<VERIFIED_MATCH_DOSSIER>`. Never hallucinate numbers.\n"
    "- Address the interviewee directly ('you' / their name).\n"
    "- Return STRICT JSON as an array of 3 objects with no extra filler:\n"
    '  [{"question_index": 1, "role_slot": "...", "angle": "short_snake_case", "question": "..."}, ...]'
)

PLAYER_INTERVIEWS_DDL = """
CREATE TABLE IF NOT EXISTS player_interviews (
    id                          BIGSERIAL PRIMARY KEY,
    season_id                   INTEGER NOT NULL,
    season_key                  TEXT NOT NULL DEFAULT '',
    match_id                    INTEGER NOT NULL,
    matchweek                   INTEGER NOT NULL,
    question_index              SMALLINT NOT NULL,
    role_slot                   TEXT NOT NULL,
    home_team_id                INTEGER NOT NULL,
    home_team_name              TEXT NOT NULL,
    away_team_id                INTEGER NOT NULL,
    away_team_name              TEXT NOT NULL,
    home_score                  INTEGER NOT NULL,
    away_score                  INTEGER NOT NULL,
    target_app_user_id          INTEGER NOT NULL,
    target_player_name          TEXT NOT NULL,
    target_team_id              INTEGER NOT NULL,
    target_team_name            TEXT NOT NULL,
    target_telegram_user_id     BIGINT,
    target_telegram_username    TEXT,
    question_text               TEXT NOT NULL,
    question_angle              TEXT NOT NULL DEFAULT '',
    context_summary             JSONB NOT NULL DEFAULT '{}'::jsonb,
    generator_model             TEXT,
    telegram_chat_id            BIGINT,
    telegram_message_id         BIGINT UNIQUE,
    status                      TEXT NOT NULL DEFAULT 'awaiting_reply',
    reply_message_id            BIGINT,
    responder_telegram_user_id  BIGINT,
    responder_telegram_username TEXT,
    audio_file_id               TEXT,
    audio_mime_type             TEXT,
    audio_duration_sec          INTEGER,
    transcript_original         TEXT,
    transcript_english          TEXT,
    transcription_model         TEXT,
    translation_model           TEXT,
    asked_at                    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    answered_at                 TIMESTAMPTZ,
    hater_central_used_at       TIMESTAMPTZ,
    pundits_used_at             TIMESTAMPTZ,
    UNIQUE (season_id, match_id, question_index)
);

ALTER TABLE player_interviews
    ADD COLUMN IF NOT EXISTS hater_central_used_at TIMESTAMPTZ;
ALTER TABLE player_interviews
    ADD COLUMN IF NOT EXISTS pundits_used_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_player_interviews_msg
    ON player_interviews (telegram_message_id)
    WHERE telegram_message_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_player_interviews_match
    ON player_interviews (season_id, match_id);

CREATE INDEX IF NOT EXISTS idx_player_interviews_status
    ON player_interviews (status, asked_at DESC);
"""


def normalize_postgres_url(url: str) -> str:
    if not url:
        return ""
    for prefix in (
        "postgresql+psycopg://",
        "postgresql+psycopg2://",
        "postgresql+asyncpg://",
        "postgres://",
    ):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


def _resolved_chat_id() -> int:
    raw = (settings.COMMENTARY_CHAT_ID or settings.TELEGRAM_GROUP_CHAT_ID or "").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        return 0


def _collect_gemini_api_keys() -> List[Tuple[int, str]]:
    keys: List[Tuple[int, str]] = []
    k1 = (settings.GEMINI_API_KEY or "").strip()
    k2 = (settings.GEMINI_API_KEY_2 or "").strip()
    if k1:
        keys.append((1, k1))
    if k2 and k2 != k1:
        keys.append((2, k2))
    return keys


def is_interview_push_configured() -> bool:
    if not (settings.COMMENTARY_BOT_TOKEN or "").strip():
        return False
    if _resolved_chat_id() == 0:
        return False
    if not (settings.STATE_DATABASE_URL or "").strip():
        return False
    if not _collect_gemini_api_keys():
        return False
    return True


def _redact(text_val: str, secrets: Sequence[str] = ()) -> str:
    out = re.sub(r"://([^:/@\s]+):([^@\s]+)@", r"://\1:<REDACTED>@", str(text_val))
    for secret in secrets:
        if secret and secret in out:
            out = out.replace(secret, "<REDACTED>")
    return out


def _compute_season_key(teams: Sequence[Team]) -> str:
    parts = [
        f"{t.id}:{min(t.player1_id, t.player2_id)}-{max(t.player1_id, t.player2_id)}"
        for t in sorted(teams, key=lambda x: x.id)
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _is_forfeit_match(
    home_score: Optional[int],
    away_score: Optional[int],
    stats: Sequence[MatchStat],
) -> bool:
    if home_score is None or away_score is None:
        return False
    if sorted((int(home_score), int(away_score))) != [0, 3]:
        return False
    if not stats:
        return True
    return all(
        int(st.total_points or 0) == 0 and int(st.goals or 0) == 0 and int(st.assists or 0) == 0
        for st in stats
    )


def _load_player_links(db: Session) -> Dict[int, Dict[str, Any]]:
    """Return `{app_user_id: {telegram_user_id, telegram_username, efootball_username}}`."""
    is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
    table = "bot.player_links" if is_pg else "bot_player_links"
    try:
        rows = db.execute(
            text(
                f"SELECT app_user_id, telegram_user_id, telegram_username, efootball_username FROM {table}"
            )
        ).fetchall()
    except Exception:
        # Table may not exist yet (especially in fresh dev/test SQLite databases)
        try:
            db.rollback()
        except Exception:
            pass
        return {}
    return {
        int(r[0]): {
            "telegram_user_id": int(r[1]),
            "telegram_username": str(r[2]) if r[2] is not None else None,
            "efootball_username": str(r[3] or ""),
        }
        for r in rows
    }


def _top_performer_key(p: Dict[str, Any]) -> Tuple[int, int, int, int]:
    return (
        int(p["match_goals"]) + int(p["match_assists"]),
        int(p["match_points"]),
        int(p["match_goals"]),
        -int(p["app_user_id"]),
    )


def _loser_storyline_key(p: Dict[str, Any]) -> Tuple[int, int, int, int, int]:
    zero_ga = 1 if (int(p["match_goals"]) + int(p["match_assists"])) == 0 else 0
    return (
        zero_ga,
        -int(p["match_points"]),
        -(int(p["match_goals"]) + int(p["match_assists"])),
        int(p["match_goals"]),
        -int(p["app_user_id"]),
    )


def select_interview_responders(
    players: Sequence[Dict[str, Any]],
    home_score: int,
    away_score: int,
) -> List[Dict[str, Any]]:
    """
    Fixed-split 3-question responder selection:
    - Decisive: winner, loser, standout_or_underperformer (remaining 2).
    - Draw: home_rep, away_rep, standout_or_underperformer (remaining 2).
    - Always prefers players linked in `bot.player_links`. Returns [] if 0 players are linked.
    """
    linked_all = [p for p in players if p.get("telegram_user_id") is not None]
    if not linked_all:
        return []

    home_players = [p for p in players if p["side"] == "home"]
    away_players = [p for p in players if p["side"] == "away"]
    used_ids: set[int] = set()
    assignments: List[Dict[str, Any]] = []

    def _pick_slot(pool: Sequence[Dict[str, Any]], sort_fn) -> Dict[str, Any]:
        avail_linked = [
            p for p in pool if p.get("telegram_user_id") is not None and int(p["app_user_id"]) not in used_ids
        ]
        if avail_linked:
            return max(avail_linked, key=sort_fn)
        fb_unused = [
            p for p in linked_all if int(p["app_user_id"]) not in used_ids
        ]
        if fb_unused:
            return max(fb_unused, key=sort_fn)
        return max(linked_all, key=sort_fn)

    if home_score != away_score:
        win_pool = home_players if home_score > away_score else away_players
        lose_pool = away_players if home_score > away_score else home_players

        winner = _pick_slot(win_pool, _top_performer_key)
        used_ids.add(int(winner["app_user_id"]))
        assignments.append(
            {
                "question_index": 1,
                "role_slot": "winner",
                "player": winner,
                "reason": (
                    f"Winning team standout ({winner['match_goals']}G {winner['match_assists']}A, "
                    f"{winner['match_points']} pts)"
                ),
            }
        )

        loser = _pick_slot(lose_pool, _loser_storyline_key)
        used_ids.add(int(loser["app_user_id"]))
        assignments.append(
            {
                "question_index": 2,
                "role_slot": "loser",
                "player": loser,
                "reason": (
                    f"Losing team storyline ({loser['match_goals']}G {loser['match_assists']}A, "
                    f"{loser['match_points']} pts)"
                ),
            }
        )
    else:
        home_rep = _pick_slot(home_players, _top_performer_key)
        used_ids.add(int(home_rep["app_user_id"]))
        assignments.append(
            {
                "question_index": 1,
                "role_slot": "home_rep",
                "player": home_rep,
                "reason": (
                    f"Home team rep in draw ({home_rep['match_goals']}G {home_rep['match_assists']}A, "
                    f"{home_rep['match_points']} pts)"
                ),
            }
        )

        away_rep = _pick_slot(away_players, _top_performer_key)
        used_ids.add(int(away_rep["app_user_id"]))
        assignments.append(
            {
                "question_index": 2,
                "role_slot": "away_rep",
                "player": away_rep,
                "reason": (
                    f"Away team rep in draw ({away_rep['match_goals']}G {away_rep['match_assists']}A, "
                    f"{away_rep['match_points']} pts)"
                ),
            }
        )

    avg_pts = sum(int(p["match_points"]) for p in players) / len(players) if players else 0.0

    def _extreme_key(p: Dict[str, Any]) -> Tuple[float, int, int]:
        return (
            abs(int(p["match_points"]) - avg_pts),
            int(p["match_goals"]) + int(p["match_assists"]),
            -int(p["app_user_id"]),
        )

    remaining_linked = [p for p in linked_all if int(p["app_user_id"]) not in used_ids]
    third = max(remaining_linked, key=_extreme_key) if remaining_linked else max(linked_all, key=_extreme_key)
    role_desc = "Standout" if int(third["match_points"]) >= avg_pts else "Underperformer"
    assignments.append(
        {
            "question_index": 3,
            "role_slot": "standout_or_underperformer",
            "player": third,
            "reason": (
                f"{role_desc} vs match avg {avg_pts:.1f} pts "
                f"({third['match_goals']}G {third['match_assists']}A, {third['match_points']} pts)"
            ),
        }
    )
    return assignments


def _fixture_summary(m: Match, team_id: int, teams_by_id: Dict[int, Team]) -> Dict[str, Any]:
    is_home = m.home_team_id == team_id
    opp_id = m.away_team_id if is_home else m.home_team_id
    opp_name = teams_by_id[opp_id].name if opp_id in teams_by_id else f"Team #{opp_id}"
    gf = int(m.home_score or 0) if is_home else int(m.away_score or 0)
    ga = int(m.away_score or 0) if is_home else int(m.home_score or 0)
    return {
        "mw": int(m.matchweek),
        "opponent": opp_name,
        "venue": "H" if is_home else "A",
        "score": f"{gf}-{ga}",
        "result": "W" if gf > ga else ("L" if gf < ga else "D"),
    }


def build_match_interview_context(db: Session, match_id: int) -> Optional[Dict[str, Any]]:
    """Load match stats, standings, recent form, H2H, and `bot.player_links` tags from League DB."""
    match = (
        db.query(Match)
        .options(
            joinedload(Match.home_team).joinedload(Team.player1),
            joinedload(Match.home_team).joinedload(Team.player2),
            joinedload(Match.away_team).joinedload(Team.player1),
            joinedload(Match.away_team).joinedload(Team.player2),
            joinedload(Match.player_stats).joinedload(MatchStat.user),
        )
        .filter(Match.id == int(match_id))
        .first()
    )
    if match is None or match.status != MatchStatus.ACCEPTED:
        return None
    if match.home_score is None or match.away_score is None:
        return None
    if _is_forfeit_match(match.home_score, match.away_score, match.player_stats):
        return None

    links_map = _load_player_links(db)
    teams = db.query(Team).filter(Team.season_id == match.season_id).all()
    teams_by_id = {t.id: t for t in teams}
    season_key = _compute_season_key(teams)

    official_matches = (
        db.query(Match)
        .options(joinedload(Match.player_stats))
        .filter(
            Match.season_id == match.season_id,
            Match.status.in_(COUNTED_MATCH_STATUSES),
        )
        .order_by(Match.matchweek.desc(), Match.id.desc())
        .all()
    )

    forfeit_ids = {
        m.id
        for m in official_matches
        if m.status == MatchStatus.ACCEPTED
        and _is_forfeit_match(m.home_score, m.away_score, m.player_stats)
    }

    # Pre-index player season totals and recent form (point-in-time prior fixtures for recent_form)
    match_order_key = (int(match.matchweek), int(match.id))
    player_totals: Dict[int, Dict[str, Any]] = {}
    for m in official_matches:
        if m.status != MatchStatus.ACCEPTED or m.id in forfeit_ids:
            continue
        is_prior = (int(m.matchweek), int(m.id)) < match_order_key
        for st in m.player_stats:
            entry = player_totals.setdefault(
                int(st.user_id),
                {"matches": 0, "points": 0, "goals": 0, "assists": 0, "recent": []},
            )
            entry["matches"] += 1
            entry["points"] += int(st.total_points or 0)
            entry["goals"] += int(st.goals or 0)
            entry["assists"] += int(st.assists or 0)
            if is_prior and len(entry["recent"]) < 3:
                entry["recent"].append(
                    {
                        "mw": int(m.matchweek),
                        "score": f"{m.home_score}-{m.away_score}",
                        "pts": int(st.total_points or 0),
                        "g": int(st.goals or 0),
                        "a": int(st.assists or 0),
                    }
                )

    # Previous season lookup (used for both H2H history and veterans-vs-newcomers flag)
    prev_h2h: List[Dict[str, Any]] = []
    prev_season_user_ids: Optional[set[int]] = None
    prev_season = (
        db.query(Season)
        .filter(Season.id != match.season_id)
        .order_by(Season.season_number.desc(), Season.id.desc())
        .first()
    )
    if prev_season is not None:
        prev_teams = db.query(Team).filter(Team.season_id == prev_season.id).all()
        prev_t_by_id = {t.id: t for t in prev_teams}
        prev_season_user_ids = {
            int(row[0])
            for row in db.query(SeasonPlayer.user_id).filter(SeasonPlayer.season_id == prev_season.id).all()
        }
        for pt in prev_teams:
            prev_season_user_ids.add(int(pt.player1_id))
            prev_season_user_ids.add(int(pt.player2_id))

        h_name_low = match.home_team.name.strip().lower()
        a_name_low = match.away_team.name.strip().lower()
        prev_matches = (
            db.query(Match)
            .filter(
                Match.season_id == prev_season.id,
                Match.status.in_(COUNTED_MATCH_STATUSES),
            )
            .all()
        )
        for pm in prev_matches:
            ht = prev_t_by_id.get(pm.home_team_id)
            at = prev_t_by_id.get(pm.away_team_id)
            if ht is None or at is None:
                continue
            if {ht.name.strip().lower(), at.name.strip().lower()} == {h_name_low, a_name_low}:
                prev_h2h.append(
                    {
                        "mw": int(pm.matchweek),
                        "home": ht.name,
                        "away": at.name,
                        "score": f"{pm.home_score}-{pm.away_score}",
                    }
                )

    match_stats_by_uid = {int(st.user_id): st for st in match.player_stats}
    players: List[Dict[str, Any]] = []
    for side, team in (("home", match.home_team), ("away", match.away_team)):
        for user in (team.player1, team.player2):
            uid = int(user.id)
            st = match_stats_by_uid.get(uid)
            link = links_map.get(uid)
            tot = player_totals.get(uid, {"matches": 0, "points": 0, "goals": 0, "assists": 0, "recent": []})
            s_matches = int(tot["matches"])
            s_pts = int(tot["points"])
            players.append(
                {
                    "app_user_id": uid,
                    "name": user.name,
                    "efootball_username": user.efootball_username,
                    "team_id": int(team.id),
                    "team_name": team.name,
                    "side": side,
                    "is_newcomer": (uid not in prev_season_user_ids) if prev_season_user_ids is not None else False,
                    "match_points": int(st.total_points or 0) if st else 0,
                    "match_goals": int(st.goals or 0) if st else 0,
                    "match_assists": int(st.assists or 0) if st else 0,
                    "telegram_user_id": int(link["telegram_user_id"]) if link else None,
                    "telegram_username": link["telegram_username"] if link else None,
                    "season_matches": s_matches,
                    "season_points": s_pts,
                    "season_goals": int(tot["goals"]),
                    "season_assists": int(tot["assists"]),
                    "season_avg_points": round(s_pts / s_matches, 2) if s_matches > 0 else 0.0,
                    "recent_form": tot["recent"],
                }
            )

    responders = select_interview_responders(players, int(match.home_score), int(match.away_score))
    if not responders:
        return None

    # League-wide Milestone & Award Watch (MVP points, Golden Boot, Playmaker assists)
    all_user_names = (
        {
            int(u_id): str(u_name)
            for u_id, u_name in db.query(User.id, User.name)
            .filter(User.id.in_(list(player_totals.keys())))
            .all()
        }
        if player_totals
        else {}
    )
    lb_entries = []
    for uid, tot in player_totals.items():
        s_m = int(tot["matches"])
        s_p = int(tot["points"])
        lb_entries.append(
            {
                "uid": uid,
                "name": all_user_names.get(uid, f"Player #{uid}"),
                "total_points": s_p,
                "avg_points": round(s_p / s_m, 2) if s_m > 0 else 0.0,
                "goals": int(tot["goals"]),
                "assists": int(tot["assists"]),
            }
        )

    mvp_sorted = sorted(lb_entries, key=lambda x: (-x["total_points"], -x["avg_points"], x["uid"]))
    goals_sorted = sorted(lb_entries, key=lambda x: (-x["goals"], -x["assists"], -x["total_points"], x["uid"]))
    assists_sorted = sorted(lb_entries, key=lambda x: (-x["assists"], -x["goals"], -x["total_points"], x["uid"]))

    mvp_rank_map = {e["uid"]: idx + 1 for idx, e in enumerate(mvp_sorted)}
    goals_rank_map = {e["uid"]: idx + 1 for idx, e in enumerate(goals_sorted)}
    assists_rank_map = {e["uid"]: idx + 1 for idx, e in enumerate(assists_sorted)}

    top_mvp_pts = mvp_sorted[0]["total_points"] if mvp_sorted else 0
    top_goals_val = goals_sorted[0]["goals"] if goals_sorted else 0
    top_assists_val = assists_sorted[0]["assists"] if assists_sorted else 0

    leaderboard_watch = {
        "top_mvp": [
            {
                "rank": idx + 1,
                "name": e["name"],
                "total_points": e["total_points"],
                "avg_points": e["avg_points"],
            }
            for idx, e in enumerate(mvp_sorted[:3])
        ],
        "top_scorers": [
            {"rank": idx + 1, "name": e["name"], "goals": e["goals"]}
            for idx, e in enumerate(goals_sorted[:3])
        ],
        "top_assisters": [
            {"rank": idx + 1, "name": e["name"], "assists": e["assists"]}
            for idx, e in enumerate(assists_sorted[:3])
        ],
        "match_players_ranks": [
            {
                "name": p["name"],
                "mvp_rank": mvp_rank_map.get(p["app_user_id"]),
                "mvp_gap_to_1st": max(0, top_mvp_pts - p["season_points"]),
                "goals_rank": goals_rank_map.get(p["app_user_id"]),
                "goals_gap_to_1st": max(0, top_goals_val - p["season_goals"]),
                "assists_rank": assists_rank_map.get(p["app_user_id"]),
                "assists_gap_to_1st": max(0, top_assists_val - p["season_assists"]),
            }
            for p in players
        ],
    }

    standings_rows = calculate_standings(db, season_id=match.season_id)
    standings_by_tid = {int(r.team_id): r.model_dump() for r in standings_rows}

    def _recent_for_team(tid: int) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for m in official_matches:
            if (int(m.matchweek), int(m.id)) >= match_order_key:
                continue
            if m.home_team_id == tid or m.away_team_id == tid:
                out.append(_fixture_summary(m, tid, teams_by_id))
            if len(out) >= 4:
                break
        return out

    h2h_cur = [
        _fixture_summary(m, match.home_team_id, teams_by_id)
        for m in official_matches
        if (int(m.matchweek), int(m.id)) < match_order_key
        and m.status == MatchStatus.ACCEPTED
        and {m.home_team_id, m.away_team_id} == {match.home_team_id, match.away_team_id}
    ]

    return {
        "season_id": int(match.season_id),
        "season_key": season_key,
        "match_id": int(match.id),
        "matchweek": int(match.matchweek),
        "home_team_id": int(match.home_team_id),
        "home_team_name": match.home_team.name,
        "away_team_id": int(match.away_team_id),
        "away_team_name": match.away_team.name,
        "home_score": int(match.home_score),
        "away_score": int(match.away_score),
        "players": players,
        "responders": responders,
        "standings": {
            "total_teams": len(teams),
            "home": standings_by_tid.get(int(match.home_team_id)),
            "away": standings_by_tid.get(int(match.away_team_id)),
        },
        "leaderboard_watch": leaderboard_watch,
        "home_recent_fixtures": _recent_for_team(int(match.home_team_id)),
        "away_recent_fixtures": _recent_for_team(int(match.away_team_id)),
        "h2h_current_season": h2h_cur,
        "h2h_previous_season": prev_h2h,
    }


def _fallback_questions(context: Dict[str, Any]) -> Tuple[List[Dict[str, str]], str]:
    scoreline = f"{context['home_team_name']} {context['home_score']}-{context['away_score']} {context['away_team_name']}"
    out: List[Dict[str, str]] = []
    for r in context["responders"]:
        p = r["player"]
        slot = r["role_slot"]
        if slot == "winner":
            q = (
                f"After finishing {scoreline} with {p['match_goals']}G {p['match_assists']}A and "
                f"{p['match_points']} points, do you feel {p['team_name']} are hitting peak form?"
            )
            angle = "winner_reaction"
        elif slot == "loser":
            q = (
                f"That {scoreline} defeat leaves questions after you posted {p['match_goals']}G "
                f"{p['match_assists']}A ({p['match_points']} pts). What went wrong out there?"
            )
            angle = "loser_accountability"
        elif slot in ("home_rep", "away_rep"):
            q = (
                f"It finished {scoreline} with you recording {p['match_goals']}G {p['match_assists']}A "
                f"({p['match_points']} pts). Does that feel like a point gained or two dropped?"
            )
            angle = "draw_verdict"
        else:
            q = (
                f"You posted {p['match_points']} points ({p['match_goals']}G {p['match_assists']}A) in "
                f"{scoreline} against a season average of {p['season_avg_points']}. How do you assess your display?"
            )
            angle = "form_check"
        out.append({"role_slot": slot, "angle": angle, "question": q})
    return out, "fallback_template"


def _parse_questions_json(raw_text: str, expected_count: int) -> Optional[List[Dict[str, str]]]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
    except Exception:
        return None
    if not isinstance(parsed, list) or len(parsed) != expected_count:
        return None

    out: List[Dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            return None
        q = str(item.get("question") or "").strip()
        if not q:
            return None
        out.append(
            {
                "role_slot": str(item.get("role_slot") or ""),
                "angle": str(item.get("angle") or "match_reaction").strip()[:60],
                "question": q,
            }
        )
    return out


def generate_interview_questions(
    context: Dict[str, Any],
    api_keys: Sequence[Tuple[int, str]],
) -> Tuple[List[Dict[str, str]], str]:
    """Call Gemini REST API (`v1beta`) to generate 3 stat-grounded interview questions."""
    if not api_keys:
        return _fallback_questions(context)

    dossier_payload = {
        "match": {
            "match_id": context["match_id"],
            "matchweek": context["matchweek"],
            "home_team": context["home_team_name"],
            "away_team": context["away_team_name"],
            "home_score": context["home_score"],
            "away_score": context["away_score"],
        },
        "standings": context["standings"],
        "leaderboard_watch": context.get("leaderboard_watch") or {},
        "home_recent_fixtures": context["home_recent_fixtures"],
        "away_recent_fixtures": context["away_recent_fixtures"],
        "h2h_current_season": context["h2h_current_season"],
        "h2h_previous_season": context["h2h_previous_season"],
        "players_in_match": context["players"],
        "assigned_questions": [
            {
                "question_index": r["question_index"],
                "role_slot": r["role_slot"],
                "player_name": r["player"]["name"],
                "team_name": r["player"]["team_name"],
                "reason": r["reason"],
            }
            for r in context["responders"]
        ],
    }

    prompt = (
        f"{QUESTION_SYSTEM_PROMPT}\n\n"
        f"<VERIFIED_MATCH_DOSSIER>\n{json.dumps(dossier_payload, ensure_ascii=False, indent=2)}\n</VERIFIED_MATCH_DOSSIER>"
    )

    secret_vals = [k for _, k in api_keys]
    for model, temperature in QUESTION_MODELS:
        for key_id, api_key in api_keys:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                f"?key={api_key}"
            )
            body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": temperature,
                    "responseMimeType": "application/json",
                },
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                parts = (
                    ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")
                    or []
                )
                raw_text = "".join(str(pt.get("text") or "") for pt in parts)
                parsed = _parse_questions_json(raw_text, len(context["responders"]))
                if parsed is not None:
                    return parsed, f"{model} (key #{key_id})"
                logger.warning("Invalid JSON from %s (key #%d) for match %s.", model, key_id, context["match_id"])
            except Exception as exc:
                logger.warning(
                    "Gemini interview generation failed (%s key #%d): %s",
                    model,
                    key_id,
                    _redact(str(exc), secret_vals),
                )

    return _fallback_questions(context)


def format_interview_message_html(
    question_index: int,
    total_questions: int,
    context: Dict[str, Any],
    responder: Dict[str, Any],
    question_text: str,
) -> str:
    p = responder["player"]
    esc_name = html.escape(str(p["name"]))
    esc_team = html.escape(str(p["team_name"]))
    esc_home = html.escape(str(context["home_team_name"]))
    esc_away = html.escape(str(context["away_team_name"]))
    esc_q = html.escape(question_text.strip())
    tg_id = p.get("telegram_user_id")
    mention = f'<a href="tg://user?id={tg_id}">{esc_name}</a>' if tg_id is not None else esc_name
    return (
        f"🎙️ <b>Post-Match Press Conference ({question_index}/{total_questions})</b>\n"
        f"<b>MW{context['matchweek']}:</b> {esc_home} {context['home_score']}–{context['away_score']} {esc_away}\n\n"
        f"<b>To:</b> {mention} ({esc_team})\n"
        f"{esc_q}\n\n"
        f"<i>Reply directly to this message with a voice note.</i>"
    )


def send_commentary_html_message(
    bot_token: str,
    chat_id: int,
    text_html: str,
) -> Optional[int]:
    """Send an HTML Telegram message via stdlib urllib with retry/backoff and token redaction."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": int(chat_id),
        "text": text_html[:4096],
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    encoded = json.dumps(payload).encode("utf-8")

    for attempt in range(len(_RETRY_DELAYS) + 1):
        req = urllib.request.Request(
            url,
            data=encoded,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok") and isinstance(data.get("result"), dict):
                return int(data["result"]["message_id"])
            logger.warning("Commentary sendMessage rejected: %s", _redact(str(data), (bot_token,)))
            return None
        except urllib.error.HTTPError as exc:
            body_text = ""
            try:
                body_text = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            if exc.code == 429 and attempt < len(_RETRY_DELAYS):
                retry_after = _RETRY_DELAYS[attempt]
                try:
                    retry_after = float(json.loads(body_text).get("parameters", {}).get("retry_after", retry_after))
                except Exception:
                    pass
                time.sleep(min(60.0, max(1.0, retry_after)))
                continue
            if exc.code >= 500 and attempt < len(_RETRY_DELAYS):
                time.sleep(_RETRY_DELAYS[attempt])
                continue
            logger.warning(
                "Commentary sendMessage HTTP %s: %s",
                exc.code,
                _redact(body_text[:200], (bot_token,)),
            )
            return None
        except Exception as exc:
            if attempt < len(_RETRY_DELAYS):
                time.sleep(_RETRY_DELAYS[attempt])
                continue
            logger.warning("Commentary sendMessage failed: %s", _redact(str(exc), (bot_token,)))
            return None
    return None


def _default_state_db_opener(state_database_url: str):
    import psycopg2

    return psycopg2.connect(normalize_postgres_url(state_database_url), connect_timeout=15)


def _state_has_match(state_conn, season_id: int, match_id: int) -> bool:
    with state_conn.cursor() as cur:
        cur.execute(PLAYER_INTERVIEWS_DDL)
        cur.execute(
            "SELECT 1 FROM player_interviews WHERE season_id = %s AND match_id = %s LIMIT 1",
            (int(season_id), int(match_id)),
        )
        exists = cur.fetchone() is not None
    state_conn.commit()
    return exists


def _insert_interview_rows(state_conn, rows: Sequence[Dict[str, Any]]) -> None:
    from psycopg2.extras import Json

    with state_conn.cursor() as cur:
        for r in rows:
            cur.execute(
                """
                INSERT INTO player_interviews (
                    season_id, season_key, match_id, matchweek, question_index, role_slot,
                    home_team_id, home_team_name, away_team_id, away_team_name,
                    home_score, away_score, target_app_user_id, target_player_name,
                    target_team_id, target_team_name, target_telegram_user_id,
                    target_telegram_username, question_text, question_angle,
                    context_summary, generator_model, telegram_chat_id,
                    telegram_message_id, status, asked_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s
                )
                ON CONFLICT (season_id, match_id, question_index) DO NOTHING
                """,
                (
                    int(r["season_id"]),
                    r["season_key"],
                    int(r["match_id"]),
                    int(r["matchweek"]),
                    int(r["question_index"]),
                    r["role_slot"],
                    int(r["home_team_id"]),
                    r["home_team_name"],
                    int(r["away_team_id"]),
                    r["away_team_name"],
                    int(r["home_score"]),
                    int(r["away_score"]),
                    int(r["target_app_user_id"]),
                    r["target_player_name"],
                    int(r["target_team_id"]),
                    r["target_team_name"],
                    int(r["target_telegram_user_id"]) if r["target_telegram_user_id"] is not None else None,
                    r["target_telegram_username"],
                    r["question_text"],
                    r["question_angle"],
                    Json(dict(r["context_summary"] or {})),
                    r["generator_model"],
                    int(r["telegram_chat_id"]) if r["telegram_chat_id"] is not None else None,
                    int(r["telegram_message_id"]) if r["telegram_message_id"] is not None else None,
                    "awaiting_reply",
                    r["asked_at"],
                ),
            )
    state_conn.commit()


def dispatch_match_interview(
    match_id: int,
    season_id: Optional[int] = None,
    session_factory: Callable[[], Session] = SessionLocal,
    *,
    state_db_opener: Callable[[str], Any] = _default_state_db_opener,
    has_existing_fn: Callable[[Any, int, int], bool] = _state_has_match,
    insert_rows_fn: Callable[[Any, Sequence[Dict[str, Any]]], None] = _insert_interview_rows,
    question_generator: Callable[[Dict[str, Any], Sequence[Tuple[int, str]]], Tuple[List[Dict[str, str]], str]] = generate_interview_questions,
    message_sender: Callable[[str, int, str], Optional[int]] = send_commentary_html_message,
) -> bool:
    """Generate 3 dynamic questions, send 3 tagged HTML messages, and save rows to STATE_DATABASE_URL."""
    if not is_interview_push_configured():
        return False

    bot_token = (settings.COMMENTARY_BOT_TOKEN or "").strip()
    chat_id = _resolved_chat_id()
    state_url = (settings.STATE_DATABASE_URL or "").strip()
    api_keys = _collect_gemini_api_keys()

    db: Session = session_factory()
    state_conn = None
    try:
        context = build_match_interview_context(db, int(match_id))
        if context is None:
            logger.info("Skipping interview dispatch for match %s (not accepted, forfeit, or unlinked).", match_id)
            return False

        resolved_season_id = int(season_id if season_id is not None else context["season_id"])
        state_conn = state_db_opener(state_url)
        if has_existing_fn(state_conn, resolved_season_id, int(match_id)):
            logger.info("Interviews already exist for season=%s match=%s; skipping.", resolved_season_id, match_id)
            return True

        questions, model_used = question_generator(context, api_keys)
        now_utc = datetime.now(timezone.utc)
        context_summary = {
            "match_score": f"{context['home_team_name']} {context['home_score']}-{context['away_score']} {context['away_team_name']}",
            "matchweek": context["matchweek"],
            "standings": context["standings"],
            "h2h_count": len(context["h2h_current_season"]) + len(context["h2h_previous_season"]),
            "player_stats": [
                {
                    "app_user_id": p["app_user_id"],
                    "name": p["name"],
                    "team": p["team_name"],
                    "pts": p["match_points"],
                    "g": p["match_goals"],
                    "a": p["match_assists"],
                }
                for p in context["players"]
            ],
        }

        rows: List[Dict[str, Any]] = []
        total = len(context["responders"])
        for idx, (responder, q_item) in enumerate(zip(context["responders"], questions)):
            p = responder["player"]
            msg_html = format_interview_message_html(
                question_index=responder["question_index"],
                total_questions=total,
                context=context,
                responder=responder,
                question_text=q_item["question"],
            )
            msg_id = message_sender(bot_token, chat_id, msg_html)
            if idx < total - 1:
                time.sleep(0.5)
            rows.append(
                {
                    "season_id": resolved_season_id,
                    "season_key": context["season_key"],
                    "match_id": context["match_id"],
                    "matchweek": context["matchweek"],
                    "question_index": responder["question_index"],
                    "role_slot": responder["role_slot"],
                    "home_team_id": context["home_team_id"],
                    "home_team_name": context["home_team_name"],
                    "away_team_id": context["away_team_id"],
                    "away_team_name": context["away_team_name"],
                    "home_score": context["home_score"],
                    "away_score": context["away_score"],
                    "target_app_user_id": p["app_user_id"],
                    "target_player_name": p["name"],
                    "target_team_id": p["team_id"],
                    "target_team_name": p["team_name"],
                    "target_telegram_user_id": p.get("telegram_user_id"),
                    "target_telegram_username": p.get("telegram_username"),
                    "question_text": q_item["question"],
                    "question_angle": q_item.get("angle") or "match_reaction",
                    "context_summary": context_summary,
                    "generator_model": model_used,
                    "telegram_chat_id": chat_id,
                    "telegram_message_id": msg_id,
                    "asked_at": now_utc,
                }
            )

        insert_rows_fn(state_conn, rows)
        logger.info(
            "Dispatched %d post-match interview questions for match %s (model=%s).",
            len(rows),
            match_id,
            model_used,
        )
        return True
    except Exception:
        logger.exception("Error dispatching player interview for match %s", match_id)
        return False
    finally:
        if state_conn is not None:
            try:
                state_conn.close()
            except Exception:
                pass
        db.close()
