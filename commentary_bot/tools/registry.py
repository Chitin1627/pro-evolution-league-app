"""Registers SeasonSnapshot-bound name-based Python functions as Gemini Tools (zero DB IDs exposed)."""

from functools import wraps
import logging
from typing import Any, Callable, Dict, List, Optional

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.tools import anomaly_tools, compare_tools, match_tools, split_tools, timeline_tools

logger = logging.getLogger(__name__)


def _safe_tool(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
    """Catch unexpected tool-call argument/type errors so AFC never crashes mid-turn."""

    @wraps(fn)
    def _wrapper(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            logger.warning("Tool '%s' handled bad input/error (%s): %s", fn.__name__, type(exc).__name__, exc)
            return {"error": f"{type(exc).__name__}: {exc}"}

    return _wrapper


def build_gemini_tools(snapshot: SeasonSnapshot) -> List[Callable[..., Dict[str, Any]]]:
    """
    Create 9 clean, typed callables bound to `snapshot` for `google-genai` tool calling.
    Uses human-readable team/player names so Gemini never sees internal database IDs.
    """

    @_safe_tool
    def get_season_context(matchweek: Optional[int] = None) -> Dict[str, Any]:
        """Get active matchweek status, league totals, pending/disputed fixtures, team form, and roster."""
        mw = int(matchweek) if matchweek is not None else None
        return timeline_tools.get_season_context(snapshot, matchweek=mw)

    @_safe_tool
    def query_standings_timeline(
        from_mw: int = 1,
        to_mw: Optional[int] = None,
        team_name: Optional[str] = None,
        include_tiebreakers: bool = True,
    ) -> Dict[str, Any]:
        """Get cumulative team standings (MW1, MW1..2, ..., MW1..N), rank changes, point gaps, and tiebreakers."""
        tid = snapshot.resolve_team_id(team_name) if team_name is not None else None
        if team_name is not None and tid is None:
            return {"error": f"Unknown team '{team_name}'"}
        return timeline_tools.query_standings_timeline(
            snapshot,
            from_mw=int(from_mw),
            to_mw=int(to_mw) if to_mw is not None else None,
            team_id=tid,
            include_tiebreakers=bool(include_tiebreakers),
        )

    @_safe_tool
    def query_player_timeline(
        player_name: Optional[str] = None,
        metric: str = "total_points",
        from_mw: int = 1,
        to_mw: Optional[int] = None,
        view: str = "cumulative",
    ) -> Dict[str, Any]:
        """
        Get player stats across MW1..N.
        metric: 'total_points' | 'goals' | 'assists'.
        view: 'cumulative' | 'per_mw' | 'streaks' | 'form_swing'.
        """
        uid = snapshot.resolve_player_id(player_name) if player_name is not None else None
        if player_name is not None and uid is None:
            return {"error": f"Unknown player '{player_name}'"}
        return timeline_tools.query_player_timeline(
            snapshot,
            user_id=uid,
            metric=str(metric),
            from_mw=int(from_mw),
            to_mw=int(to_mw) if to_mw is not None else None,
            view=str(view),
        )

    @_safe_tool
    def query_matches_and_h2h(
        matchweek: Optional[int] = None,
        team_name: Optional[str] = None,
        opponent_name: Optional[str] = None,
        status: Optional[str] = None,
        include_box_score: bool = True,
    ) -> Dict[str, Any]:
        """Query fixtures/results by matchweek, team_name, opponent_name, or status ('accepted', 'pending', 'disputed')."""
        tid = snapshot.resolve_team_id(team_name) if team_name is not None else None
        oid = snapshot.resolve_team_id(opponent_name) if opponent_name is not None else None
        if team_name is not None and tid is None:
            return {"error": f"Unknown team '{team_name}'"}
        if opponent_name is not None and oid is None:
            return {"error": f"Unknown opponent '{opponent_name}'"}
        return match_tools.query_matches_and_h2h(
            snapshot,
            matchweek=int(matchweek) if matchweek is not None else None,
            team_id=tid,
            opponent_id=oid,
            status=str(status) if status is not None else None,
            include_box_score=bool(include_box_score),
        )

    @_safe_tool
    def query_splits_and_chemistry(
        entity_type: str,
        entity_name: str,
        mode: str = "duo_chemistry",
    ) -> Dict[str, Any]:
        """
        Analyze duo carry/passenger balance or opponent splits.
        entity_type: 'team' | 'player'. mode: 'duo_chemistry' | 'by_opponent'.
        """
        etype = str(entity_type).strip().lower()
        eid = (
            snapshot.resolve_player_id(entity_name)
            if etype == "player"
            else snapshot.resolve_team_id(entity_name)
        )
        if eid is None:
            return {"error": f"Unknown {etype} '{entity_name}'"}
        return split_tools.query_splits_and_chemistry(
            snapshot,
            entity_type=etype,
            entity_id=eid,
            mode=str(mode),
        )

    @_safe_tool
    def simulate_without_player(
        player_name: str,
        remove_stat: str = "goals",
    ) -> Dict[str, Any]:
        """Simulate removing a player's 'goals' or 'goal_contributions' and recompute the 5-tier table."""
        uid = snapshot.resolve_player_id(player_name)
        if uid is None:
            return {"error": f"Unknown player '{player_name}'"}
        return split_tools.simulate_without_player(
            snapshot,
            user_id=uid,
            remove_stat=str(remove_stat),
        )

    @_safe_tool
    def scan_anomalies(
        matchweek: Optional[int] = None,
        category: str = "all",
        polarity: str = "all",
    ) -> Dict[str, Any]:
        """Scan for ranked storylines across 17 two-sided axes (polarity: 'all' | 'negative' | 'positive')."""
        return anomaly_tools.scan_anomalies(
            snapshot,
            matchweek=int(matchweek) if matchweek is not None else None,
            category=str(category),
            polarity=str(polarity),
        )

    @_safe_tool
    def compare_players(
        player1_name: str,
        player2_name: str,
    ) -> Dict[str, Any]:
        """Compare two players side-by-side: points, goals, assists, rank, recent form, duo/H2H splits, and deltas."""
        uid1 = snapshot.resolve_player_id(player1_name)
        if uid1 is None:
            return {"error": f"Unknown player '{player1_name}'"}
        uid2 = snapshot.resolve_player_id(player2_name)
        if uid2 is None:
            return {"error": f"Unknown player '{player2_name}'"}
        return compare_tools.compare_players(snapshot, uid1, uid2)

    @_safe_tool
    def compare_teams(
        team1_name: str,
        team2_name: str,
    ) -> Dict[str, Any]:
        """Compare two teams side-by-side: table rank, W/D/L, GD, form, duo split, deltas, and full H2H record."""
        tid1 = snapshot.resolve_team_id(team1_name)
        if tid1 is None:
            return {"error": f"Unknown team '{team1_name}'"}
        tid2 = snapshot.resolve_team_id(team2_name)
        if tid2 is None:
            return {"error": f"Unknown team '{team2_name}'"}
        return compare_tools.compare_teams(snapshot, tid1, tid2)

    return [
        get_season_context,
        query_standings_timeline,
        query_player_timeline,
        query_matches_and_h2h,
        query_splits_and_chemistry,
        simulate_without_player,
        scan_anomalies,
        compare_players,
        compare_teams,
    ]
