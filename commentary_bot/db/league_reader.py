"""Strictly read-only parameterized psycopg queries against Main League NeonDB."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, List, Optional

import psycopg

logger = logging.getLogger(__name__)

DB_CONNECT_TIMEOUT_SEC = 15
DB_MAX_RETRIES = 3


@dataclass(frozen=True)
class PlayerRecord:
    """Non-admin registered player (excludes sensitive auth/preference data)."""

    id: int
    name: str
    efootball_username: str


@dataclass(frozen=True)
class TeamRecord:
    """2v2 paired team."""

    id: int
    name: str
    leader_id: Optional[int]
    player1_id: int
    player2_id: int


@dataclass(frozen=True)
class MatchRecord:
    """Scheduled or completed fixture."""

    id: int
    matchweek: int
    home_team_id: int
    away_team_id: int
    home_score: Optional[int]
    away_score: Optional[int]
    status: str
    deadline: Optional[datetime]
    submitted_at: Optional[datetime]
    verified_at: Optional[datetime]


@dataclass(frozen=True)
class MatchStatRecord:
    """Individual player stats for an official match."""

    match_id: int
    user_id: int
    total_points: int
    goals: int
    assists: int


@dataclass(frozen=True)
class PlayerLinkRecord:
    """Telegram-to-league player link from `bot.player_links`."""

    app_user_id: int
    telegram_user_id: int
    telegram_username: Optional[str]
    efootball_username: str


@dataclass(frozen=True)
class LeagueBundle:
    """Raw single-burst snapshot payload from Main League NeonDB."""

    settings: Dict[str, Any]
    teams: List[TeamRecord]
    players: List[PlayerRecord]
    matches: List[MatchRecord]
    match_stats: List[MatchStatRecord]
    previous_bundle: Optional["LeagueBundle"] = None


def _utc_or_none(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def fetch_settings(conn: psycopg.AsyncConnection[Any]) -> Dict[str, Any]:
    """Fetch tournament state and stat toggles from `public.system_settings`."""
    cur = await conn.execute("SELECT key, value FROM public.system_settings;")
    raw = {str(r[0]): str(r[1]) for r in await cur.fetchall()}

    def _bool(key: str, default: bool = False) -> bool:
        val = raw.get(key)
        return default if val is None else val.lower() in ("true", "1", "yes")

    def _int(key: str, default: int = 1) -> int:
        val = raw.get(key)
        try:
            return int(val) if val is not None else default
        except ValueError:
            return default

    return {
        "registration_open": _bool("registration_open", True),
        "preferences_open": _bool("preferences_open", False),
        "team_setup_open": _bool("team_setup_open", False),
        "season_live": _bool("season_live", False),
        "round_robin_multiplier": _int("round_robin_multiplier", 2),
        "matches_per_week": _int("matches_per_week", 1),
        "current_matchweek": _int("current_matchweek", 1),
        "week_end_day": _int("week_end_day", 3),
        "week_end_time_ist": raw.get("week_end_time_ist", "23:59:59"),
        "track_points": _bool("track_points", True),
        "track_goals": _bool("track_goals", True),
        "track_assists": _bool("track_assists", True),
        "current_season_id": _int("current_season_id", 1),
    }


async def fetch_teams(
    conn: psycopg.AsyncConnection[Any],
    team_id: Optional[int] = None,
    season_id: Optional[int] = None,
) -> List[TeamRecord]:
    """Fetch teams from `public.teams`, optionally filtered by `team_id` and/or `season_id`."""
    clauses: List[str] = []
    params: List[Any] = []
    if team_id is not None:
        clauses.append("id = %s")
        params.append(int(team_id))
    if season_id is not None:
        clauses.append("season_id = %s")
        params.append(int(season_id))

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    cur = await conn.execute(
        f"""
        SELECT id, name, leader_id, player1_id, player2_id
        FROM public.teams
        {where_sql}
        ORDER BY id ASC;
        """,
        tuple(params),
    )

    rows = await cur.fetchall()
    return [
        TeamRecord(
            id=int(r[0]),
            name=str(r[1]),
            leader_id=int(r[2]) if r[2] is not None else None,
            player1_id=int(r[3]),
            player2_id=int(r[4]),
        )
        for r in rows
    ]


async def fetch_players(
    conn: psycopg.AsyncConnection[Any],
    user_id: Optional[int] = None,
    season_id: Optional[int] = None,
) -> List[PlayerRecord]:
    """Fetch non-admin players (never reads `hashed_password` or `preferences`)."""
    clauses: List[str] = ["u.is_admin = FALSE"]
    params: List[Any] = []

    if user_id is not None:
        clauses.append("u.id = %s")
        params.append(int(user_id))
    if season_id is not None:
        clauses.append(
            "(EXISTS (SELECT 1 FROM public.season_players sp WHERE sp.season_id = %s AND sp.user_id = u.id) "
            "OR EXISTS (SELECT 1 FROM public.teams t WHERE t.season_id = %s AND (t.player1_id = u.id OR t.player2_id = u.id)))"
        )
        params.extend([int(season_id), int(season_id)])

    where_sql = "WHERE " + " AND ".join(clauses)
    cur = await conn.execute(
        f"""
        SELECT u.id, u.name, u.efootball_username
        FROM public.users u
        {where_sql}
        ORDER BY u.id ASC;
        """,
        tuple(params),
    )

    rows = await cur.fetchall()
    return [
        PlayerRecord(
            id=int(r[0]),
            name=str(r[1]),
            efootball_username=str(r[2]),
        )
        for r in rows
    ]


async def fetch_matches(
    conn: psycopg.AsyncConnection[Any],
    matchweek: Optional[int] = None,
    team_id: Optional[int] = None,
    status: Optional[str] = None,
    season_id: Optional[int] = None,
) -> List[MatchRecord]:
    """
    Fetch fixtures from `public.matches`.
    `status=None` returns all statuses (including `pending` upcoming fixtures).
    """
    clauses: List[str] = []
    params: List[Any] = []

    if season_id is not None:
        clauses.append("season_id = %s")
        params.append(int(season_id))
    if matchweek is not None:
        clauses.append("matchweek = %s")
        params.append(int(matchweek))
    if team_id is not None:
        clauses.append("(home_team_id = %s OR away_team_id = %s)")
        params.extend([int(team_id), int(team_id)])
    if status is not None:
        clauses.append("LOWER(status::text) = %s")
        params.append(status.strip().lower())

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    cur = await conn.execute(
        f"""
        SELECT
            id, matchweek, home_team_id, away_team_id,
            home_score, away_score, LOWER(status::text),
            deadline, submitted_at, verified_at
        FROM public.matches
        {where_sql}
        ORDER BY matchweek ASC, id ASC;
        """,
        tuple(params),
    )

    rows = await cur.fetchall()
    return [
        MatchRecord(
            id=int(r[0]),
            matchweek=int(r[1]),
            home_team_id=int(r[2]),
            away_team_id=int(r[3]),
            home_score=int(r[4]) if r[4] is not None else None,
            away_score=int(r[5]) if r[5] is not None else None,
            status=str(r[6]).lower(),
            deadline=_utc_or_none(r[7]),
            submitted_at=_utc_or_none(r[8]),
            verified_at=_utc_or_none(r[9]),
        )
        for r in rows
    ]


async def fetch_match_stats(
    conn: psycopg.AsyncConnection[Any],
    matchweek: Optional[int] = None,
    user_id: Optional[int] = None,
    accepted_only: bool = True,
    season_id: Optional[int] = None,
) -> List[MatchStatRecord]:
    """
    Fetch individual player match stats from `public.match_stats`.
    Defaults to `accepted_only=True` so only official verified stats are loaded.
    """
    clauses: List[str] = []
    params: List[Any] = []

    if season_id is not None:
        clauses.append("m.season_id = %s")
        params.append(int(season_id))
    if accepted_only:
        clauses.append("UPPER(m.status::text) = 'ACCEPTED'")
    if matchweek is not None:
        clauses.append("m.matchweek = %s")
        params.append(int(matchweek))
    if user_id is not None:
        clauses.append("ms.user_id = %s")
        params.append(int(user_id))

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    cur = await conn.execute(
        f"""
        SELECT ms.match_id, ms.user_id, ms.total_points, ms.goals, ms.assists
        FROM public.match_stats ms
        JOIN public.matches m ON m.id = ms.match_id
        {where_sql}
        ORDER BY m.matchweek ASC, m.id ASC, ms.id ASC;
        """,
        tuple(params),
    )

    rows = await cur.fetchall()
    return [
        MatchStatRecord(
            match_id=int(r[0]),
            user_id=int(r[1]),
            total_points=int(r[2]),
            goals=int(r[3]),
            assists=int(r[4]),
        )
        for r in rows
    ]


async def fetch_previous_season_id(
    conn: psycopg.AsyncConnection[Any],
    current_season_id: int,
) -> Optional[int]:
    """Return the most recent season ID prior to `current_season_id`, if any exists."""
    try:
        cur = await conn.execute(
            """
            SELECT s.id
            FROM public.seasons s
            WHERE s.id <> %s
              AND EXISTS (SELECT 1 FROM public.teams t WHERE t.season_id = s.id)
            ORDER BY s.season_number DESC, s.id DESC
            LIMIT 1;
            """,
            (int(current_season_id),),
        )
        row = await cur.fetchone()
        if row is not None:
            return int(row[0])
    except Exception:
        # Fallback if `public.seasons` is unavailable or differently structured
        pass

    cur = await conn.execute(
        """
        SELECT DISTINCT season_id
        FROM public.teams
        WHERE season_id < %s
        ORDER BY season_id DESC
        LIMIT 1;
        """,
        (int(current_season_id),),
    )
    row = await cur.fetchone()
    return int(row[0]) if row is not None else None


async def fetch_league_bundle(
    database_url: str,
    check_season_live: bool = True,
    season_id: Optional[int] = None,
    *,
    allow_previous_season_fallback: bool = False,
    include_previous_season: bool = False,
) -> Optional[LeagueBundle]:
    """
    Open 1 short-lived read-only connection, fetch active-season primitives (and optionally
    previous-season reference / off-season fallback), and close immediately so NeonDB scales
    to zero. Retries transient NeonDB cold-start errors.
    Returns `None` if `season_live` is False and `allow_previous_season_fallback` is False.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(1, DB_MAX_RETRIES + 1):
        try:
            async with await psycopg.AsyncConnection.connect(
                conninfo=database_url,
                connect_timeout=DB_CONNECT_TIMEOUT_SEC,
                options="-c default_transaction_read_only=on",
            ) as conn:
                async def _read_all() -> Optional[LeagueBundle]:
                    settings = await fetch_settings(conn)
                    current_sid = (
                        int(season_id)
                        if season_id is not None
                        else int(settings.get("current_season_id", 1))
                    )
                    using_previous = False
                    sid = current_sid

                    if check_season_live and not settings["season_live"]:
                        if not allow_previous_season_fallback:
                            return None
                        # Prefer current season only if it already has completed official matches;
                        # otherwise step back to the previous completed season.
                        cur_matches = await fetch_matches(conn, season_id=current_sid)
                        has_official_matches = any(
                            m.status in ("accepted", "auto_drawn") for m in cur_matches
                        )
                        if has_official_matches:
                            sid = current_sid
                        else:
                            prev_sid = await fetch_previous_season_id(conn, current_sid)
                            if prev_sid is not None:
                                sid = prev_sid
                                using_previous = True
                            elif await fetch_teams(conn, season_id=current_sid):
                                sid = current_sid
                            else:
                                return None

                    settings["loaded_season_id"] = sid
                    settings["using_previous_season"] = using_previous
                    teams = await fetch_teams(conn, season_id=sid)
                    players = await fetch_players(conn, season_id=sid)
                    matches = await fetch_matches(conn, season_id=sid)
                    match_stats = await fetch_match_stats(
                        conn, accepted_only=True, season_id=sid
                    )

                    previous_bundle: Optional[LeagueBundle] = None
                    if include_previous_season and not using_previous:
                        prev_sid = await fetch_previous_season_id(conn, sid)
                        if prev_sid is not None:
                            prev_settings = dict(settings)
                            prev_settings["loaded_season_id"] = prev_sid
                            prev_settings["season_live"] = False
                            prev_settings["using_previous_season"] = True
                            prev_teams = await fetch_teams(conn, season_id=prev_sid)
                            if prev_teams:
                                prev_players = await fetch_players(conn, season_id=prev_sid)
                                prev_matches = await fetch_matches(conn, season_id=prev_sid)
                                prev_stats = await fetch_match_stats(
                                    conn, accepted_only=True, season_id=prev_sid
                                )
                                previous_bundle = LeagueBundle(
                                    settings=prev_settings,
                                    teams=prev_teams,
                                    players=prev_players,
                                    matches=prev_matches,
                                    match_stats=prev_stats,
                                )

                    return LeagueBundle(
                        settings=settings,
                        teams=teams,
                        players=players,
                        matches=matches,
                        match_stats=match_stats,
                        previous_bundle=previous_bundle,
                    )

                return await asyncio.wait_for(_read_all(), timeout=20.0)
        except (psycopg.OperationalError, psycopg.InterfaceError, OSError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt < DB_MAX_RETRIES:
                backoff = 1.5 * (2 ** (attempt - 1))
                logger.warning(
                    "NeonDB read attempt %d/%d failed (%s); retrying in %.1fs...",
                    attempt,
                    DB_MAX_RETRIES,
                    type(exc).__name__,
                    backoff,
                )
                await asyncio.sleep(backoff)
            else:
                logger.error("NeonDB read failed after %d attempts.", DB_MAX_RETRIES)

    assert last_exc is not None
    redacted_msg = re.sub(r"://([^:/@\s]+):([^@\s]+)@", r"://\1:<REDACTED>@", str(last_exc))
    raise RuntimeError(
        f"Database connection failed after {DB_MAX_RETRIES} retries ({type(last_exc).__name__}): {redacted_msg}"
    ) from None


async def fetch_player_links(database_url: str) -> Dict[int, PlayerLinkRecord]:
    """
    Open a short-lived read-only connection and fetch `{app_user_id: PlayerLinkRecord}`
    from `bot.player_links`. Returns `{}` if the table does not exist yet.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(1, DB_MAX_RETRIES + 1):
        try:
            async with await psycopg.AsyncConnection.connect(
                conninfo=database_url,
                connect_timeout=DB_CONNECT_TIMEOUT_SEC,
                options="-c default_transaction_read_only=on",
            ) as conn:
                async def _read_links() -> Dict[int, PlayerLinkRecord]:
                    try:
                        cur = await conn.execute(
                            """
                            SELECT app_user_id, telegram_user_id, telegram_username, efootball_username
                            FROM bot.player_links;
                            """
                        )
                        rows = await cur.fetchall()
                    except psycopg.errors.UndefinedTable:
                        return {}
                    return {
                        int(r[0]): PlayerLinkRecord(
                            app_user_id=int(r[0]),
                            telegram_user_id=int(r[1]),
                            telegram_username=str(r[2]) if r[2] is not None else None,
                            efootball_username=str(r[3]),
                        )
                        for r in rows
                    }

                return await asyncio.wait_for(_read_links(), timeout=15.0)
        except (psycopg.OperationalError, psycopg.InterfaceError, OSError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt < DB_MAX_RETRIES:
                backoff = 1.5 * (2 ** (attempt - 1))
                logger.warning(
                    "NeonDB player_links read attempt %d/%d failed (%s); retrying in %.1fs...",
                    attempt,
                    DB_MAX_RETRIES,
                    type(exc).__name__,
                    backoff,
                )
                await asyncio.sleep(backoff)
            else:
                logger.error("NeonDB player_links read failed after %d attempts.", DB_MAX_RETRIES)

    assert last_exc is not None
    redacted_msg = re.sub(r"://([^:/@\s]+):([^@\s]+)@", r"://\1:<REDACTED>@", str(last_exc))
    raise RuntimeError(
        f"Database player_links read failed after {DB_MAX_RETRIES} retries "
        f"({type(last_exc).__name__}): {redacted_msg}"
    ) from None
