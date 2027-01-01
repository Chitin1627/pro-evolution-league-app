from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cmp_to_key
from typing import Any, Dict, List, Optional, Set, Tuple

import psycopg
from psycopg_pool import AsyncConnectionPool


@dataclass(frozen=True)
class PlayerLink:
    telegram_user_id: int
    app_user_id: int
    telegram_username: Optional[str]
    efootball_username: str
    linked_at: datetime


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def compute_standings_from_records(
    teams: List[Dict[str, Any]],
    official_matches: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Exact 5-tier Premier League standings calculation matching `app/services/standings.py`:
    1. Points descending
    2. Goal Difference descending
    3. Head-to-Head mini-league among tied group (H2H Points, H2H GD, H2H GF)
    4. Overall Goals For descending
    5. Team Name ascending
    """
    stats: Dict[int, Dict[str, Any]] = {}
    for t in teams:
        tid = int(t["id"])
        p1 = t["player1"]
        p2 = t["player2"]
        stats[tid] = {
            "team_id": tid,
            "team_name": str(t["name"]),
            "leader_name": t.get("leader_name"),
            "members": [
                f"{p1['name']} (@{p1['efootball_username']})",
                f"{p2['name']} (@{p2['efootball_username']})",
            ],
            "played": 0,
            "won": 0,
            "drawn": 0,
            "lost": 0,
            "goals_for": 0,
            "goals_against": 0,
            "goal_difference": 0,
            "points": 0,
        }

    for m in official_matches:
        hs = m.get("home_score")
        as_ = m.get("away_score")
        if hs is None or as_ is None:
            continue
        htid = int(m["home_team_id"])
        atid = int(m["away_team_id"])
        if htid not in stats or atid not in stats:
            continue

        h = stats[htid]
        a = stats[atid]
        hs_i, as_i = int(hs), int(as_)

        h["played"] += 1
        a["played"] += 1
        h["goals_for"] += hs_i
        h["goals_against"] += as_i
        a["goals_for"] += as_i
        a["goals_against"] += hs_i

        if hs_i > as_i:
            h["won"] += 1
            h["points"] += 3
            a["lost"] += 1
        elif hs_i < as_i:
            a["won"] += 1
            a["points"] += 3
            h["lost"] += 1
        else:
            h["drawn"] += 1
            a["drawn"] += 1
            h["points"] += 1
            a["points"] += 1

    for row in stats.values():
        row["goal_difference"] = row["goals_for"] - row["goals_against"]

    buckets: Dict[Tuple[int, int], Set[int]] = defaultdict(set)
    for tid, row in stats.items():
        buckets[(row["points"], row["goal_difference"])].add(tid)

    h2h_metrics: Dict[int, Tuple[int, int, int]] = {tid: (0, 0, 0) for tid in stats}
    for tied_group in buckets.values():
        if len(tied_group) <= 1:
            continue
        mini_pts: Dict[int, int] = defaultdict(int)
        mini_gf: Dict[int, int] = defaultdict(int)
        mini_ga: Dict[int, int] = defaultdict(int)

        for m in official_matches:
            htid = int(m["home_team_id"])
            atid = int(m["away_team_id"])
            hs = m.get("home_score")
            as_ = m.get("away_score")
            if htid in tied_group and atid in tied_group and hs is not None and as_ is not None:
                hs_i, as_i = int(hs), int(as_)
                mini_gf[htid] += hs_i
                mini_ga[htid] += as_i
                mini_gf[atid] += as_i
                mini_ga[atid] += hs_i
                if hs_i > as_i:
                    mini_pts[htid] += 3
                elif hs_i < as_i:
                    mini_pts[atid] += 3
                else:
                    mini_pts[htid] += 1
                    mini_pts[atid] += 1

        for tid in tied_group:
            h2h_metrics[tid] = (
                mini_pts[tid],
                mini_gf[tid] - mini_ga[tid],
                mini_gf[tid],
            )

    def _compare_rows(r1: Dict[str, Any], r2: Dict[str, Any]) -> int:
        if r1["points"] != r2["points"]:
            return -1 if r1["points"] > r2["points"] else 1
        if r1["goal_difference"] != r2["goal_difference"]:
            return -1 if r1["goal_difference"] > r2["goal_difference"] else 1
        h1 = h2h_metrics[r1["team_id"]]
        h2 = h2h_metrics[r2["team_id"]]
        if h1 != h2:
            return -1 if h1 > h2 else 1
        if r1["goals_for"] != r2["goals_for"]:
            return -1 if r1["goals_for"] > r2["goals_for"] else 1
        return -1 if r1["team_name"].lower() < r2["team_name"].lower() else 1

    sorted_rows = sorted(stats.values(), key=cmp_to_key(_compare_rows))
    return [
        {"position": idx, **row}
        for idx, row in enumerate(sorted_rows, start=1)
    ]


class BotDatabase:
    """
    Async NeonDB PostgreSQL access layer.
    All SQL queries use strict `%s` server-side parameter binding (PQexecParams)
    to prevent SQL injection.
    """

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._pool: Optional[AsyncConnectionPool] = None

    async def open(self) -> None:
        self._pool = AsyncConnectionPool(
            conninfo=self._database_url,
            min_size=1,
            max_size=2,
            open=False,
            check=AsyncConnectionPool.check_connection,
            kwargs={"autocommit": True},
        )
        await self._pool.open()
        await self.init_schema()

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise RuntimeError("BotDatabase pool is not open.")
        return self._pool

    async def init_schema(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS bot;")
            try:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bot.player_links (
                        telegram_user_id   BIGINT PRIMARY KEY,
                        app_user_id        INTEGER UNIQUE NOT NULL
                                           REFERENCES public.users(id) ON DELETE CASCADE,
                        telegram_username  TEXT,
                        efootball_username TEXT NOT NULL,
                        linked_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
            except psycopg.errors.UndefinedTable:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bot.player_links (
                        telegram_user_id   BIGINT PRIMARY KEY,
                        app_user_id        INTEGER UNIQUE NOT NULL,
                        telegram_username  TEXT,
                        efootball_username TEXT NOT NULL,
                        linked_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )

            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot.announced_events (
                    event_key  TEXT PRIMARY KEY,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot.matchweek_pins (
                    matchweek         INTEGER PRIMARY KEY,
                    pinned_message_id BIGINT NOT NULL,
                    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )

    # -----------------------------------------------------------------------
    # `bot.*` Schema Operations
    # -----------------------------------------------------------------------
    @staticmethod
    def _row_to_link(row: tuple) -> PlayerLink:
        return PlayerLink(
            telegram_user_id=int(row[0]),
            app_user_id=int(row[1]),
            telegram_username=row[2],
            efootball_username=row[3],
            linked_at=row[4],
        )

    async def get_link_by_tg(self, telegram_user_id: int) -> Optional[PlayerLink]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT telegram_user_id, app_user_id, telegram_username, efootball_username, linked_at
                FROM bot.player_links
                WHERE telegram_user_id = %s
                """,
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_link(row) if row else None

    async def get_link_by_app_user(self, app_user_id: int) -> Optional[PlayerLink]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT telegram_user_id, app_user_id, telegram_username, efootball_username, linked_at
                FROM bot.player_links
                WHERE app_user_id = %s
                """,
                (app_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_link(row) if row else None

    async def get_all_links_by_app_id(self) -> Dict[int, PlayerLink]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT telegram_user_id, app_user_id, telegram_username, efootball_username, linked_at
                FROM bot.player_links
                """
            )
            rows = await cur.fetchall()
            return {int(r[1]): self._row_to_link(r) for r in rows}

    async def create_link(
        self,
        telegram_user_id: int,
        app_user_id: int,
        telegram_username: Optional[str],
        efootball_username: str,
    ) -> PlayerLink:
        clean_tg = telegram_username.lstrip("@").lower() if telegram_username else None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO bot.player_links (
                    telegram_user_id, app_user_id, telegram_username, efootball_username
                )
                VALUES (%s, %s, %s, %s)
                RETURNING telegram_user_id, app_user_id, telegram_username, efootball_username, linked_at
                """,
                (telegram_user_id, app_user_id, clean_tg, efootball_username),
            )
            row = await cur.fetchone()
            assert row is not None
            return self._row_to_link(row)

    async def delete_link_by_tg(self, telegram_user_id: int) -> Optional[PlayerLink]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                DELETE FROM bot.player_links
                WHERE telegram_user_id = %s
                RETURNING telegram_user_id, app_user_id, telegram_username, efootball_username, linked_at
                """,
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_link(row) if row else None

    async def delete_link_by_identifier(self, identifier: str) -> Optional[PlayerLink]:
        raw = identifier.strip()
        no_at = raw.lstrip("@").lower()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                DELETE FROM bot.player_links
                WHERE LOWER(efootball_username) = %s
                   OR (telegram_username IS NOT NULL AND LOWER(telegram_username) = %s)
                RETURNING telegram_user_id, app_user_id, telegram_username, efootball_username, linked_at
                """,
                (raw.lower(), no_at),
            )
            row = await cur.fetchone()
            return self._row_to_link(row) if row else None

    async def is_announced_empty(self) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT 1 FROM bot.announced_events LIMIT 1;")
            return (await cur.fetchone()) is None

    async def has_announced(self, event_key: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM bot.announced_events WHERE event_key = %s;",
                (event_key,),
            )
            return (await cur.fetchone()) is not None

    async def try_mark_announced(self, event_key: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO bot.announced_events (event_key)
                VALUES (%s)
                ON CONFLICT (event_key) DO NOTHING
                RETURNING event_key
                """,
                (event_key,),
            )
            return (await cur.fetchone()) is not None

    async def clear_season_state(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "TRUNCATE TABLE bot.announced_events, bot.matchweek_pins;"
            )

    async def get_pin(self, matchweek: int) -> Optional[int]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT pinned_message_id FROM bot.matchweek_pins WHERE matchweek = %s;",
                (matchweek,),
            )
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def get_all_pins(self) -> Dict[int, int]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT matchweek, pinned_message_id FROM bot.matchweek_pins ORDER BY matchweek ASC;"
            )
            rows = await cur.fetchall()
            return {int(r[0]): int(r[1]) for r in rows}

    async def upsert_pin(self, matchweek: int, message_id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO bot.matchweek_pins (matchweek, pinned_message_id, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (matchweek) DO UPDATE
                    SET pinned_message_id = EXCLUDED.pinned_message_id,
                        updated_at = NOW()
                """,
                (matchweek, message_id),
            )

    async def delete_pin(self, matchweek: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM bot.matchweek_pins WHERE matchweek = %s;",
                (matchweek,),
            )

    # -----------------------------------------------------------------------
    # Read-Only `public.*` League Queries (<0.5s, Keeps Render Asleep)
    # -----------------------------------------------------------------------
    async def get_settings(self) -> Dict[str, Any]:
        async with self.pool.connection() as conn:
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

    async def _resolve_season_id(self, season_id: Optional[int] = None) -> int:
        if season_id is not None:
            return int(season_id)
        cfg = await self.get_settings()
        return int(cfg.get("current_season_id", 1))

    async def get_teams(self, season_id: Optional[int] = None) -> List[Dict[str, Any]]:
        sid = await self._resolve_season_id(season_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                    t.id,
                    t.season_id,
                    t.name,
                    t.leader_id,
                    ul.name AS leader_name,
                    u1.id, u1.name, u1.efootball_username,
                    u2.id, u2.name, u2.efootball_username
                FROM public.teams t
                JOIN public.users u1 ON u1.id = t.player1_id
                JOIN public.users u2 ON u2.id = t.player2_id
                LEFT JOIN public.users ul ON ul.id = t.leader_id
                WHERE t.season_id = %s
                ORDER BY t.id ASC
                """,
                (sid,),
            )
            rows = await cur.fetchall()

        return [
            {
                "id": int(r[0]),
                "season_id": int(r[1]),
                "name": str(r[2]),
                "leader_id": int(r[3]) if r[3] is not None else None,
                "leader_name": str(r[4]) if r[4] is not None else None,
                "player1": {
                    "id": int(r[5]),
                    "name": str(r[6]),
                    "efootball_username": str(r[7]),
                },
                "player2": {
                    "id": int(r[8]),
                    "name": str(r[9]),
                    "efootball_username": str(r[10]),
                },
            }
            for r in rows
        ]

    async def get_matches(
        self,
        matchweek: Optional[int] = None,
        status: Optional[str] = None,
        season_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        sid = await self._resolve_season_id(season_id)
        teams = await self.get_teams(season_id=sid)
        team_map = {int(t["id"]): t for t in teams}
        user_team_lookup: Dict[int, int] = {}
        for t in teams:
            user_team_lookup[int(t["player1"]["id"])] = int(t["id"])
            user_team_lookup[int(t["player2"]["id"])] = int(t["id"])

        clauses: List[str] = ["m.season_id = %s"]
        params: List[Any] = [sid]
        if matchweek is not None:
            clauses.append("m.matchweek = %s")
            params.append(int(matchweek))
        if status is not None:
            clauses.append("LOWER(m.status) = %s")
            params.append(status.strip().lower())

        where_sql = "WHERE " + " AND ".join(clauses)

        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT
                    m.id, m.season_id, m.matchweek, m.home_team_id, m.away_team_id,
                    m.home_score, m.away_score, m.status,
                    m.deadline, m.submitted_at, m.verified_at
                FROM public.matches m
                {where_sql}
                ORDER BY m.matchweek ASC, m.id ASC
                """,
                tuple(params),
            )
            match_rows = await cur.fetchall()

            if not match_rows:
                return []

            match_ids = [int(r[0]) for r in match_rows]
            stat_cur = await conn.execute(
                """
                SELECT
                    ms.id, ms.match_id, ms.user_id,
                    u.name, u.efootball_username,
                    ms.total_points, ms.goals, ms.assists
                FROM public.match_stats ms
                LEFT JOIN public.users u ON u.id = ms.user_id
                WHERE ms.match_id = ANY(%s)
                ORDER BY ms.id ASC
                """,
                (match_ids,),
            )
            stat_rows = await stat_cur.fetchall()

        stats_by_match: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for sr in stat_rows:
            uid = int(sr[2])
            stats_by_match[int(sr[1])].append(
                {
                    "id": int(sr[0]),
                    "user_id": uid,
                    "user_name": str(sr[3]) if sr[3] is not None else f"User #{uid}",
                    "efootball_username": str(sr[4]) if sr[4] is not None else "",
                    "team_id": user_team_lookup.get(uid),
                    "total_points": int(sr[5]),
                    "goals": int(sr[6]),
                    "assists": int(sr[7]),
                }
            )

        out: List[Dict[str, Any]] = []
        for mr in match_rows:
            mid = int(mr[0])
            htid = int(mr[3])
            atid = int(mr[4])
            ht = team_map.get(htid)
            at = team_map.get(atid)
            if not ht or not at:
                continue
            out.append(
                {
                    "id": mid,
                    "season_id": int(mr[1]),
                    "matchweek": int(mr[2]),
                    "home_team_id": htid,
                    "home_team_name": ht["name"],
                    "away_team_id": atid,
                    "away_team_name": at["name"],
                    "home_score": int(mr[5]) if mr[5] is not None else None,
                    "away_score": int(mr[6]) if mr[6] is not None else None,
                    "status": str(mr[7]).lower(),
                    "deadline": _iso_or_none(mr[8]),
                    "submitted_at": _iso_or_none(mr[9]),
                    "verified_at": _iso_or_none(mr[10]),
                    "home_players": [ht["player1"], ht["player2"]],
                    "away_players": [at["player1"], at["player2"]],
                    "player_stats": stats_by_match.get(mid, []),
                }
            )
        return out

    async def get_standings(self, season_id: Optional[int] = None) -> List[Dict[str, Any]]:
        sid = await self._resolve_season_id(season_id)
        teams = await self.get_teams(season_id=sid)
        if not teams:
            return []

        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT home_team_id, away_team_id, home_score, away_score
                FROM public.matches
                WHERE season_id = %s
                  AND UPPER(status) IN ('ACCEPTED', 'AUTO_DRAWN')
                """,
                (sid,),
            )
            rows = await cur.fetchall()

        official = [
            {
                "home_team_id": int(r[0]),
                "away_team_id": int(r[1]),
                "home_score": int(r[2]) if r[2] is not None else None,
                "away_score": int(r[3]) if r[3] is not None else None,
            }
            for r in rows
        ]
        return compute_standings_from_records(teams, official)

    async def get_leaderboard(self, season_id: Optional[int] = None) -> List[Dict[str, Any]]:
        sid = await self._resolve_season_id(season_id)
        async with self.pool.connection() as conn:
            t_cur = await conn.execute(
                """
                SELECT name, player1_id, player2_id
                FROM public.teams
                WHERE season_id = %s
                """,
                (sid,),
            )
            team_rows = await t_cur.fetchall()

            e_cur = await conn.execute(
                """
                SELECT user_id
                FROM public.season_players
                WHERE season_id = %s
                """,
                (sid,),
            )
            enrolled_rows = await e_cur.fetchall()

            s_cur = await conn.execute(
                """
                SELECT ms.user_id, ms.total_points, ms.goals, ms.assists
                FROM public.match_stats ms
                JOIN public.matches m ON m.id = ms.match_id
                WHERE m.season_id = %s
                  AND UPPER(m.status) = 'ACCEPTED'
                """,
                (sid,),
            )
            stat_rows = await s_cur.fetchall()

            participant_ids: Set[int] = {int(r[0]) for r in enrolled_rows}
            user_team_map: Dict[int, str] = {}
            for tname, p1_id, p2_id in team_rows:
                p1, p2 = int(p1_id), int(p2_id)
                user_team_map[p1] = str(tname)
                user_team_map[p2] = str(tname)
                participant_ids.add(p1)
                participant_ids.add(p2)
            for uid_raw, _, _, _ in stat_rows:
                participant_ids.add(int(uid_raw))

            if not participant_ids:
                return []

            p_cur = await conn.execute(
                """
                SELECT id, name, efootball_username
                FROM public.users
                WHERE is_admin = FALSE
                  AND id = ANY(%s)
                ORDER BY id ASC
                """,
                (sorted(participant_ids),),
            )
            players = await p_cur.fetchall()

        agg: Dict[int, Dict[str, Any]] = {
            int(pid): {
                "user_id": int(pid),
                "name": str(pname),
                "efootball_username": str(ef_name),
                "team_name": user_team_map.get(int(pid)),
                "matches_played": 0,
                "total_points": 0,
                "goals": 0,
                "assists": 0,
            }
            for pid, pname, ef_name in players
        }

        for uid_raw, pts, gls, ast in stat_rows:
            uid = int(uid_raw)
            if uid in agg:
                entry = agg[uid]
                entry["matches_played"] += 1
                entry["total_points"] += int(pts)
                entry["goals"] += int(gls)
                entry["assists"] += int(ast)

        rows = list(agg.values())
        rows.sort(
            key=lambda r: (
                -r["total_points"],
                -r["goals"],
                -r["assists"],
                r["name"].lower(),
            )
        )

        result: List[Dict[str, Any]] = []
        for idx, r in enumerate(rows, start=1):
            mp = r["matches_played"]
            avg_pts = round(r["total_points"] / mp, 1) if mp > 0 else 0.0
            result.append({"rank": idx, "avg_points": avg_pts, **r})
        return result

    # -----------------------------------------------------------------------
    # Fallback Cutoff Enforcement (Used ONLY if Render Wakeup Fails at +5s)
    # -----------------------------------------------------------------------
    async def enforce_cutoff_fallback(self) -> Tuple[Set[int], Optional[int]]:
        """
        Idempotently convert expired PENDING matches to 0-0 AUTO_DRAWN and advance
        `current_matchweek` if all matches in the active matchweek have expired.
        """
        affected_mws: Set[int] = set()
        new_mw_if_advanced: Optional[int] = None

        async with self.pool.connection() as conn:
            async with conn.transaction():
                set_cur = await conn.execute(
                    """
                    SELECT key, value
                    FROM public.system_settings
                    WHERE key IN ('season_live', 'current_matchweek', 'current_season_id')
                    """
                )
                smap = {str(k): str(v) for k, v in await set_cur.fetchall()}
                try:
                    current_season_id = int(smap.get("current_season_id", "1"))
                except ValueError:
                    current_season_id = 1

                cur = await conn.execute(
                    """
                    UPDATE public.matches
                    SET home_score = 0,
                        away_score = 0,
                        status = 'AUTO_DRAWN',
                        verified_at = NOW()
                    WHERE season_id = %s
                      AND UPPER(status) = 'PENDING'
                      AND deadline IS NOT NULL
                      AND NOW() > deadline
                    RETURNING matchweek
                    """,
                    (current_season_id,),
                )
                for (mw_val,) in await cur.fetchall():
                    affected_mws.add(int(mw_val))

                season_live = smap.get("season_live", "false").lower() in (
                    "true",
                    "1",
                    "yes",
                )

                if season_live:
                    try:
                        current_mw = int(smap.get("current_matchweek", "1"))
                    except ValueError:
                        current_mw = 1

                    advanced = False
                    while True:
                        mw_cur = await conn.execute(
                            """
                            SELECT COUNT(*),
                                   COUNT(*) FILTER (WHERE deadline IS NOT NULL AND NOW() > deadline)
                            FROM public.matches
                            WHERE season_id = %s AND matchweek = %s
                            """,
                            (current_season_id, current_mw),
                        )
                        cnt_row = await mw_cur.fetchone()
                        if not cnt_row or int(cnt_row[0]) == 0 or int(cnt_row[0]) != int(cnt_row[1]):
                            break

                        nxt_cur = await conn.execute(
                            "SELECT 1 FROM public.matches WHERE season_id = %s AND matchweek = %s LIMIT 1;",
                            (current_season_id, current_mw + 1),
                        )
                        if (await nxt_cur.fetchone()) is None:
                            break

                        current_mw += 1
                        advanced = True

                    if advanced:
                        await conn.execute(
                            """
                            INSERT INTO public.system_settings (key, value)
                            VALUES ('current_matchweek', %s)
                            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                            """,
                            (str(current_mw),),
                        )
                        new_mw_if_advanced = current_mw

        return affected_mws, new_mw_if_advanced
