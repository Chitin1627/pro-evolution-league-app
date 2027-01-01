"""In-memory SeasonSnapshot builder with cumulative MW1..N team and player timelines."""

from collections import defaultdict
from dataclasses import dataclass
import hashlib
from typing import Any, Dict, List, Optional, Tuple

from commentary_bot.db.league_reader import (
    LeagueBundle,
    MatchRecord,
    MatchStatRecord,
    PlayerRecord,
    TeamRecord,
    fetch_league_bundle,
)
from commentary_bot.db.standings_math import compute_standings

OFFICIAL_STATUSES = {"accepted", "auto_drawn"}


def compute_season_key(teams: List[TeamRecord]) -> str:
    """Deterministic fingerprint of the current season's team/player roster."""
    parts = [
        f"{t.id}:{min(t.player1_id, t.player2_id)}-{max(t.player1_id, t.player2_id)}"
        for t in sorted(teams, key=lambda x: x.id)
    ]
    raw = "|".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class SeasonSnapshot:
    """
    Self-contained, read-only in-memory snapshot of the active season.
    Pre-computes cumulative MW1, MW1..2, ..., MW1..N standings & player timelines
    so all Gemini tools execute in microseconds with zero extra DB queries.
    """

    season_key: str
    settings: Dict[str, Any]
    season_live: bool
    current_matchweek: int
    total_matchweeks: int
    max_official_mw: int

    teams: List[TeamRecord]
    players: List[PlayerRecord]
    matches: List[MatchRecord]
    official_matches: List[MatchRecord]
    accepted_matches: List[MatchRecord]
    match_stats: List[MatchStatRecord]

    teams_by_id: Dict[int, TeamRecord]
    players_by_id: Dict[int, PlayerRecord]
    player_to_team_id: Dict[int, int]
    matches_by_id: Dict[int, MatchRecord]
    stats_by_match: Dict[int, List[MatchStatRecord]]
    stats_by_user: Dict[int, List[MatchStatRecord]]

    # Cumulative timelines keyed by upper matchweek bound `mw` (1..max_official_mw)
    standings_timeline: Dict[int, List[Dict[str, Any]]]
    player_timeline: Dict[int, List[Dict[str, Any]]]
    forfeit_match_ids: frozenset[int] = frozenset()
    previous_snapshot: Optional["SeasonSnapshot"] = None

    @classmethod
    def from_bundle(cls, bundle: LeagueBundle) -> "SeasonSnapshot":
        teams_by_id = {t.id: t for t in bundle.teams}
        players_by_id = {p.id: p for p in bundle.players}
        player_to_team_id: Dict[int, int] = {}
        for t in bundle.teams:
            player_to_team_id[t.player1_id] = t.id
            player_to_team_id[t.player2_id] = t.id

        matches_by_id = {m.id: m for m in bundle.matches}
        official_matches = [
            m for m in bundle.matches if m.status in OFFICIAL_STATUSES
        ]
        accepted_matches = [
            m for m in bundle.matches if m.status == "accepted"
        ]

        stats_by_match: Dict[int, List[MatchStatRecord]] = defaultdict(list)
        stats_by_user: Dict[int, List[MatchStatRecord]] = defaultdict(list)
        for st in bundle.match_stats:
            stats_by_match[st.match_id].append(st)
            stats_by_user[st.user_id].append(st)

        # Admin-overridden 3-0/0-3 forfeits leave all 4 players with 0 pts / 0 G / 0 A
        forfeit_match_ids = frozenset(
            m.id
            for m in accepted_matches
            if m.home_score is not None
            and m.away_score is not None
            and sorted((m.home_score, m.away_score)) == [0, 3]
            and all(
                st.total_points == 0 and st.goals == 0 and st.assists == 0
                for st in stats_by_match.get(m.id, ())
            )
        )

        total_matchweeks = max((m.matchweek for m in bundle.matches), default=1)
        max_official_mw = max(
            (m.matchweek for m in official_matches), default=0
        )

        standings_timeline = _build_standings_timeline(
            teams=bundle.teams,
            official_matches=official_matches,
            players_by_id=players_by_id,
            max_mw=max_official_mw,
        )
        # Exclude admin 3-0/0-3 forfeits (0/0/0 for all 4 players) from player timelines & stats;
        # they still remain in `standings_timeline` (table points) and `match_tools` (as forfeits).
        played_matches = [m for m in accepted_matches if m.id not in forfeit_match_ids]
        player_timeline = _build_player_timeline(
            players=bundle.players,
            player_to_team_id=player_to_team_id,
            teams_by_id=teams_by_id,
            accepted_matches=played_matches,
            stats_by_match=stats_by_match,
            max_mw=max_official_mw,
        )

        previous_snapshot = (
            cls.from_bundle(bundle.previous_bundle)
            if bundle.previous_bundle is not None
            else None
        )

        return cls(
            season_key=compute_season_key(bundle.teams),
            settings=bundle.settings,
            season_live=bool(bundle.settings.get("season_live", False)),
            current_matchweek=int(bundle.settings.get("current_matchweek", 1)),
            total_matchweeks=total_matchweeks,
            max_official_mw=max_official_mw,
            teams=bundle.teams,
            players=bundle.players,
            matches=bundle.matches,
            official_matches=official_matches,
            accepted_matches=accepted_matches,
            match_stats=bundle.match_stats,
            teams_by_id=teams_by_id,
            players_by_id=players_by_id,
            player_to_team_id=player_to_team_id,
            matches_by_id=matches_by_id,
            stats_by_match=dict(stats_by_match),
            stats_by_user=dict(stats_by_user),
            standings_timeline=standings_timeline,
            player_timeline=player_timeline,
            forfeit_match_ids=forfeit_match_ids,
            previous_snapshot=previous_snapshot,
        )

    def is_forfeit_match(self, match_id: int) -> bool:
        """True when a 3-0/0-3 accepted match was an admin walkover/forfeit (all 4 stats 0/0/0)."""
        return match_id in self.forfeit_match_ids

    @property
    def latest_standings(self) -> List[Dict[str, Any]]:
        """Most recent official standings table (or empty table at MW 0)."""
        key = self.max_official_mw if self.max_official_mw in self.standings_timeline else 0
        return self.standings_timeline.get(key, [])

    def resolve_team_id(self, team: Any) -> Optional[int]:
        """Resolve a team name (or integer ID) to internal `team_id`."""
        if team is None:
            return None
        if isinstance(team, int):
            return team if team in self.teams_by_id else None
        raw = str(team).strip()
        low = raw.lower()
        for t in self.teams:
            if t.name.lower() == low:
                return t.id
        if raw.isdigit():
            tid = int(raw)
            if tid in self.teams_by_id:
                return tid
        for t in self.teams:
            if low in t.name.lower():
                return t.id
        return None

    def resolve_player_id(self, player: Any) -> Optional[int]:
        """Resolve a player name or username (or integer ID) to internal `user_id`."""
        if player is None:
            return None
        if isinstance(player, int):
            return player if player in self.players_by_id else None
        raw = str(player).strip()
        low = raw.lstrip("@").lower()
        for p in self.players:
            if p.name.lower() == low or p.efootball_username.lower() == low:
                return p.id
        if raw.isdigit():
            uid = int(raw)
            if uid in self.players_by_id:
                return uid
        for p in self.players:
            if low in p.name.lower():
                return p.id
        return None

    def roster_directory(self) -> Dict[str, List[Dict[str, Any]]]:
        """Compact team & player name directory (zero raw DB IDs exposed to LLM)."""
        return {
            "teams": [
                {
                    "team_name": t.name,
                    "players": [
                        self.players_by_id[t.player1_id].name if t.player1_id in self.players_by_id else "Unknown",
                        self.players_by_id[t.player2_id].name if t.player2_id in self.players_by_id else "Unknown",
                    ],
                }
                for t in self.teams
            ],
        }

    def team_recent_form(self, team_id: int, limit: int = 5) -> Dict[str, Any]:
        """Return recent W/D/L sequence and active winless streak for a team."""
        results: List[str] = []
        for m in self.official_matches:
            if m.home_score is None or m.away_score is None:
                continue
            if m.home_team_id == team_id:
                gf, ga = m.home_score, m.away_score
            elif m.away_team_id == team_id:
                gf, ga = m.away_score, m.home_score
            else:
                continue
            results.append("W" if gf > ga else ("L" if gf < ga else "D"))

        winless_streak = 0
        for res in reversed(results):
            if res != "W":
                winless_streak += 1
            else:
                break

        recent = results[-limit:] if limit > 0 else results
        return {
            "recent_form": "-".join(recent),
            "winless_streak": winless_streak,
        }


def _build_standings_timeline(
    teams: List[TeamRecord],
    official_matches: List[MatchRecord],
    players_by_id: Dict[int, PlayerRecord],
    max_mw: int,
) -> Dict[int, List[Dict[str, Any]]]:
    timeline: Dict[int, List[Dict[str, Any]]] = {}
    if max_mw <= 0:
        timeline[0] = compute_standings(teams, [], players_by_id)
        return timeline

    prev_pos: Dict[int, int] = {}
    for mw in range(1, max_mw + 1):
        cum_matches = [m for m in official_matches if m.matchweek <= mw]
        rows = compute_standings(teams, cum_matches, players_by_id)
        enriched: List[Dict[str, Any]] = []
        for row in rows:
            tid = row["team_id"]
            pos = row["position"]
            rank_change = (prev_pos[tid] - pos) if tid in prev_pos else 0
            enriched.append({**row, "rank_change": rank_change})
            prev_pos[tid] = pos
        timeline[mw] = enriched
    return timeline


def _build_player_timeline(
    players: List[PlayerRecord],
    player_to_team_id: Dict[int, int],
    teams_by_id: Dict[int, TeamRecord],
    accepted_matches: List[MatchRecord],
    stats_by_match: Dict[int, List[MatchStatRecord]],
    max_mw: int,
) -> Dict[int, List[Dict[str, Any]]]:
    timeline: Dict[int, List[Dict[str, Any]]] = {}
    if max_mw <= 0:
        return timeline

    # Accumulate per-player totals week-by-week
    cum_mp: Dict[int, int] = defaultdict(int)
    cum_pts: Dict[int, int] = defaultdict(int)
    cum_gls: Dict[int, int] = defaultdict(int)
    cum_ast: Dict[int, int] = defaultdict(int)
    prev_ranks: Dict[str, Dict[int, int]] = {
        "total_points": {},
        "goals": {},
        "assists": {},
    }

    matches_by_mw: Dict[int, List[MatchRecord]] = defaultdict(list)
    for m in accepted_matches:
        matches_by_mw[m.matchweek].append(m)

    for mw in range(1, max_mw + 1):
        mw_mp: Dict[int, int] = defaultdict(int)
        mw_pts: Dict[int, int] = defaultdict(int)
        mw_gls: Dict[int, int] = defaultdict(int)
        mw_ast: Dict[int, int] = defaultdict(int)

        for m in matches_by_mw.get(mw, []):
            for st in stats_by_match.get(m.id, []):
                uid = st.user_id
                mw_mp[uid] += 1
                mw_pts[uid] += st.total_points
                mw_gls[uid] += st.goals
                mw_ast[uid] += st.assists

                cum_mp[uid] += 1
                cum_pts[uid] += st.total_points
                cum_gls[uid] += st.goals
                cum_ast[uid] += st.assists

        rows: List[Dict[str, Any]] = []
        for p in players:
            tid = player_to_team_id.get(p.id)
            tname = teams_by_id[tid].name if tid and tid in teams_by_id else None
            mp = cum_mp[p.id]
            pts = cum_pts[p.id]
            gls = cum_gls[p.id]
            ast = cum_ast[p.id]
            rows.append(
                {
                    "user_id": p.id,
                    "name": p.name,
                    "efootball_username": p.efootball_username,
                    "team_id": tid,
                    "team_name": tname,
                    "matches_played": mp,
                    "total_points": pts,
                    "goals": gls,
                    "assists": ast,
                    "avg_points": round(pts / mp, 2) if mp > 0 else 0.0,
                    "mw_matches": mw_mp[p.id],
                    "mw_points": mw_pts[p.id],
                    "mw_goals": mw_gls[p.id],
                    "mw_assists": mw_ast[p.id],
                }
            )

        # Compute rank & rank_change for all 3 leaderboards (MVP, Golden Boot, Playmaker)
        rank_specs = {
            "total_points": lambda r: (-r["total_points"], -r["goals"], -r["assists"], r["name"].lower()),
            "goals": lambda r: (-r["goals"], -r["total_points"], -r["assists"], r["name"].lower()),
            "assists": lambda r: (-r["assists"], -r["total_points"], -r["goals"], r["name"].lower()),
        }
        computed_ranks: Dict[str, Dict[int, Tuple[int, int]]] = {}
        for metric, sort_fn in rank_specs.items():
            ordered = sorted(rows, key=sort_fn)
            metric_map: Dict[int, Tuple[int, int]] = {}
            for idx, r in enumerate(ordered, start=1):
                uid = r["user_id"]
                chg = (prev_ranks[metric][uid] - idx) if uid in prev_ranks[metric] else 0
                metric_map[uid] = (idx, chg)
                prev_ranks[metric][uid] = idx
            computed_ranks[metric] = metric_map

        rows.sort(key=rank_specs["total_points"])
        ranked_rows: List[Dict[str, Any]] = []
        for r in rows:
            uid = r["user_id"]
            p_rank, p_chg = computed_ranks["total_points"][uid]
            g_rank, g_chg = computed_ranks["goals"][uid]
            a_rank, a_chg = computed_ranks["assists"][uid]
            ranked_rows.append(
                {
                    "rank": p_rank,
                    "rank_change": p_chg,
                    "goals_rank": g_rank,
                    "goals_rank_change": g_chg,
                    "assists_rank": a_rank,
                    "assists_rank_change": a_chg,
                    **r,
                }
            )
        timeline[mw] = ranked_rows

    return timeline


def build_previous_season_reference(snapshot: SeasonSnapshot) -> Optional[Dict[str, Any]]:
    """
    Build a compact previous-season callback payload when an active season is live:
    - Always includes previous-season player stats (MVP points, goals, assists, rank).
    - Includes previous-season table row and fixtures ONLY for teams whose 2-player roster
      is identical to the current active season.
    """
    prev = snapshot.previous_snapshot
    if prev is None or not snapshot.season_live:
        return None

    prev_players_raw = prev.player_timeline.get(prev.max_official_mw, [])
    current_player_ids = {p.id for p in snapshot.players}
    players_ref: List[Dict[str, Any]] = []
    for row in prev_players_raw:
        uid = int(row.get("user_id", 0))
        if current_player_ids and uid not in current_player_ids:
            continue
        players_ref.append(
            {
                "player_name": row.get("name"),
                "team_name": row.get("team_name"),
                "prev_rank": row.get("rank"),
                "points": row.get("total_points", 0),
                "goals": row.get("goals", 0),
                "assists": row.get("assists", 0),
                "matches": row.get("matches_played", 0),
            }
        )

    prev_team_by_roster = {
        frozenset((t.player1_id, t.player2_id)): t for t in prev.teams
    }
    prev_table_by_tid = {int(r["team_id"]): r for r in prev.latest_standings}

    unchanged_teams_ref: List[Dict[str, Any]] = []
    for cur_team in snapshot.teams:
        roster = frozenset((cur_team.player1_id, cur_team.player2_id))
        prev_team = prev_team_by_roster.get(roster)
        if prev_team is None:
            continue
        table_row = prev_table_by_tid.get(prev_team.id)
        fixtures: List[Dict[str, Any]] = []
        for m in prev.official_matches:
            if m.home_team_id != prev_team.id and m.away_team_id != prev_team.id:
                continue
            is_home = m.home_team_id == prev_team.id
            opp_id = m.away_team_id if is_home else m.home_team_id
            opp_team = prev.teams_by_id.get(opp_id)
            gf = m.home_score if is_home else m.away_score
            ga = m.away_score if is_home else m.home_score
            if gf is None or ga is None:
                continue
            result = "W" if gf > ga else ("D" if gf == ga else "L")
            fixtures.append(
                {
                    "mw": m.matchweek,
                    "opp": opp_team.name if opp_team else str(opp_id),
                    "score": f"{gf}-{ga}",
                    "res": result,
                }
            )

        team_entry: Dict[str, Any] = {
            "team_name": cur_team.name,
            "previous_team_name": prev_team.name,
        }
        if table_row is not None:
            team_entry["prev_table"] = {
                "pos": table_row.get("position"),
                "played": table_row.get("played"),
                "w": table_row.get("won"),
                "d": table_row.get("drawn"),
                "l": table_row.get("lost"),
                "gf": table_row.get("goals_for"),
                "ga": table_row.get("goals_against"),
                "gd": table_row.get("goal_difference"),
                "pts": table_row.get("points"),
            }
        if fixtures:
            team_entry["prev_fixtures"] = fixtures
        unchanged_teams_ref.append(team_entry)

    if not players_ref and not unchanged_teams_ref:
        return None

    return {
        "season_id": prev.settings.get("loaded_season_id"),
        "players": players_ref,
        "unchanged_roster_teams": unchanged_teams_ref,
    }


async def load_season_snapshot(
    database_url: str,
    check_season_live: bool = True,
    season_id: Optional[int] = None,
    *,
    allow_previous_season_fallback: bool = False,
    include_previous_season: bool = False,
) -> Optional[SeasonSnapshot]:
    """Single-burst DB read -> build in-memory SeasonSnapshot (or None if off-season and no fallback)."""
    bundle = await fetch_league_bundle(
        database_url=database_url,
        check_season_live=check_season_live,
        season_id=season_id,
        allow_previous_season_fallback=allow_previous_season_fallback,
        include_previous_season=include_previous_season,
    )
    if bundle is None:
        return None
    return SeasonSnapshot.from_bundle(bundle)
