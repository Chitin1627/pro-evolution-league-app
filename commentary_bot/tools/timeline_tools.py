"""Cumulative MW1..N standings, season context, and player stat timeline tools."""

from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional

from commentary_bot.db.league_reader import MatchStatRecord
from commentary_bot.db.snapshot import SeasonSnapshot


def _tail_streak(
    stats: List[MatchStatRecord],
    predicate: Callable[[MatchStatRecord], bool],
) -> int:
    count = 0
    for st in reversed(stats):
        if predicate(st):
            count += 1
        else:
            break
    return count


def get_season_context(
    snapshot: SeasonSnapshot,
    matchweek: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Return active matchweek context, league-wide scoring/draw rates, fixture status
    counts (accepted/pending/disputed/auto_drawn), and live mid-week climb windows.
    """
    target_mw = matchweek if matchweek is not None else snapshot.current_matchweek
    mw_matches = [m for m in snapshot.matches if m.matchweek == target_mw]

    status_counts: Dict[str, int] = defaultdict(int)
    pending_fixtures: List[Dict[str, Any]] = []
    disputed_fixtures: List[Dict[str, Any]] = []

    for m in mw_matches:
        status_counts[m.status] += 1
        ht = snapshot.teams_by_id.get(m.home_team_id)
        at = snapshot.teams_by_id.get(m.away_team_id)
        summary = {
            "home_team": ht.name if ht else "Unknown",
            "away_team": at.name if at else "Unknown",
            "status": m.status,
            "deadline": m.deadline.isoformat() if m.deadline else None,
        }
        if m.status == "pending":
            pending_fixtures.append(summary)
        elif m.status == "disputed":
            disputed_fixtures.append(summary)

    # League-wide accepted + official (accepted + auto_drawn) stats
    accepted = snapshot.accepted_matches
    official = snapshot.official_matches
    auto_drawn_count = sum(1 for m in official if m.status == "auto_drawn")
    total_goals = sum((m.home_score or 0) + (m.away_score or 0) for m in official)
    accepted_draws = sum(
        1
        for m in accepted
        if m.home_score is not None and m.home_score == m.away_score
    )
    official_draws = sum(
        1
        for m in official
        if m.home_score is not None and m.home_score == m.away_score
    )
    decisive = len(official) - official_draws

    # Live climb windows: teams with pending matches in target_mw that can overtake a higher team
    table = snapshot.latest_standings
    pending_count_by_team: Dict[int, int] = defaultdict(int)
    for m in mw_matches:
        if m.status in ("pending", "submitted", "disputed"):
            pending_count_by_team[m.home_team_id] += 1
            pending_count_by_team[m.away_team_id] += 1

    climb_windows: List[Dict[str, Any]] = []
    for idx, row in enumerate(table):
        if idx == 0:
            continue
        above = table[idx - 1]
        rem = pending_count_by_team.get(row["team_id"], 0)
        gap = above["points"] - row["points"]
        if rem > 0 and gap <= rem * 3:
            climb_windows.append(
                {
                    "team": row["team_name"],
                    "current_pos": row["position"],
                    "target_team": above["team_name"],
                    "target_pos": above["position"],
                    "points_gap": gap,
                    "remaining_mw_matches": rem,
                }
            )

    return {
        "season_live": snapshot.season_live,
        "current_matchweek": snapshot.current_matchweek,
        "inspected_matchweek": target_mw,
        "total_matchweeks": snapshot.total_matchweeks,
        "max_official_mw": snapshot.max_official_mw,
        "league_totals": {
            "official_matches": len(official),
            "accepted_matches": len(accepted),
            "auto_drawn_matches": auto_drawn_count,
            "total_goals": total_goals,
            "avg_goals_per_match": round(total_goals / len(official), 2) if official else 0.0,
            "decisive_wins": decisive,
            "draws": official_draws,
            "played_draws": accepted_draws,
        },
        "matchweek_status_counts": dict(status_counts),
        "pending_fixtures": pending_fixtures,
        "disputed_fixtures": disputed_fixtures,
        "live_climb_windows": climb_windows,
        "team_form": [
            {
                "team_name": t.name,
                **snapshot.team_recent_form(t.id),
            }
            for t in snapshot.teams
        ],
        "roster": snapshot.roster_directory(),
        "top_team": table[0]["team_name"] if table else None,
        "bottom_team": table[-1]["team_name"] if table else None,
    }


def _sanitize_standing_row(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "position": r["position"],
        "rank_change": r.get("rank_change", 0),
        "team_name": r["team_name"],
        "members": r["members"],
        "played": r["played"],
        "won": r["won"],
        "drawn": r["drawn"],
        "lost": r["lost"],
        "goals_for": r["goals_for"],
        "goals_against": r["goals_against"],
        "goal_difference": r["goal_difference"],
        "points": r["points"],
    }


def query_standings_timeline(
    snapshot: SeasonSnapshot,
    from_mw: int = 1,
    to_mw: Optional[int] = None,
    team_id: Optional[int] = None,
    include_tiebreakers: bool = True,
) -> Dict[str, Any]:
    """
    Return cumulative standings slices (MW1, MW1..2, ..., MW1..to_mw) with rank_change,
    title/wooden-spoon gaps, and tiebreaker edges.
    """
    upper = min(to_mw, snapshot.max_official_mw) if to_mw is not None else snapshot.max_official_mw
    lower = min(max(1, from_mw), max(1, upper))

    if snapshot.max_official_mw <= 0:
        zero_rows = snapshot.standings_timeline.get(0, [])
        if team_id is not None:
            zero_rows = [r for r in zero_rows if r["team_id"] == team_id]
        return {
            "max_official_mw": 0,
            "timeline": {"MW0": [_sanitize_standing_row(r) for r in zero_rows]},
            "tight_gaps_and_tiebreakers": [],
        }

    slices: Dict[str, List[Dict[str, Any]]] = {}
    for mw in range(lower, upper + 1):
        rows = snapshot.standings_timeline.get(mw, [])
        if team_id is not None:
            rows = [r for r in rows if r["team_id"] == team_id]
        slices[f"MW1..{mw}"] = [_sanitize_standing_row(r) for r in rows]

    latest = snapshot.standings_timeline.get(upper, [])
    tight_gaps: List[Dict[str, Any]] = []
    if include_tiebreakers and len(latest) >= 2:
        for i in range(len(latest) - 1):
            a, b = latest[i], latest[i + 1]
            diff = a["points"] - b["points"]
            if diff <= 3:
                tight_gaps.append(
                    {
                        "higher": f"#{a['position']} {a['team_name']} ({a['points']} pts, GD {a['goal_difference']:+d})",
                        "lower": f"#{b['position']} {b['team_name']} ({b['points']} pts, GD {b['goal_difference']:+d})",
                        "points_gap": diff,
                    }
                )

    return {
        "from_mw": lower,
        "to_mw": upper,
        "timeline": slices,
        "tight_gaps_and_tiebreakers": tight_gaps,
    }


def query_player_timeline(
    snapshot: SeasonSnapshot,
    user_id: Optional[int] = None,
    metric: str = "total_points",
    from_mw: int = 1,
    to_mw: Optional[int] = None,
    view: str = "cumulative",
) -> Dict[str, Any]:
    """
    Analyze player stats across cumulative MW1..N slices.
    - metric: 'total_points' | 'goals' | 'assists'
    - view: 'cumulative' | 'per_mw' | 'streaks' | 'form_swing'
    """
    valid_metric = metric if metric in ("total_points", "goals", "assists") else "total_points"
    rank_key_map = {
        "total_points": ("rank", "rank_change"),
        "goals": ("goals_rank", "goals_rank_change"),
        "assists": ("assists_rank", "assists_rank_change"),
    }
    rk_col, chg_col = rank_key_map[valid_metric]

    upper = min(to_mw, snapshot.max_official_mw) if to_mw is not None else snapshot.max_official_mw
    lower = min(max(1, from_mw), max(1, upper))

    if snapshot.max_official_mw <= 0:
        return {"max_official_mw": 0, "metric": valid_metric, "view": view, "players": []}

    if view in ("cumulative", "per_mw"):
        slices: Dict[str, List[Dict[str, Any]]] = {}
        for mw in range(lower, upper + 1):
            rows = list(snapshot.player_timeline.get(mw, []))
            if user_id is not None:
                rows = [r for r in rows if r["user_id"] == user_id]
            rows.sort(key=lambda r: r[rk_col])
            if view == "per_mw":
                slices[f"MW{mw}"] = [
                    {
                        "name": r["name"],
                        "team_name": r["team_name"],
                        "mw_matches": r["mw_matches"],
                        "mw_points": r["mw_points"],
                        "mw_goals": r["mw_goals"],
                        "mw_assists": r["mw_assists"],
                    }
                    for r in rows
                ]
            else:
                slices[f"MW1..{mw}"] = [
                    {
                        "rank": r[rk_col],
                        "rank_change": r[chg_col],
                        "name": r["name"],
                        "team_name": r["team_name"],
                        "matches_played": r["matches_played"],
                        "total_points": r["total_points"],
                        "goals": r["goals"],
                        "assists": r["assists"],
                        "avg_points": r["avg_points"],
                    }
                    for r in rows
                ]
        return {
            "metric": valid_metric,
            "view": view,
            "from_mw": lower,
            "to_mw": upper,
            "timeline": slices,
        }

    # Streaks & 007 blank watch (chronological via snapshot.stats_by_user)
    if view in ("streaks", "form_swing"):
        target_players = (
            [snapshot.players_by_id[user_id]]
            if user_id is not None and user_id in snapshot.players_by_id
            else snapshot.players
        )
        if view == "streaks":
            results: List[Dict[str, Any]] = []
            for p in target_players:
                p_stats = snapshot.stats_by_user.get(p.id, [])
                tid = snapshot.player_to_team_id.get(p.id)
                results.append(
                    {
                        "name": p.name,
                        "team_name": snapshot.teams_by_id[tid].name if tid in snapshot.teams_by_id else None,
                        "matches_played": len(p_stats),
                        "active_goal_streak": _tail_streak(p_stats, lambda s: s.goals > 0),
                        "active_assist_streak": _tail_streak(p_stats, lambda s: s.assists > 0),
                        "active_ga_streak": _tail_streak(p_stats, lambda s: (s.goals + s.assists) > 0),
                        "current_goal_drought_matches": _tail_streak(p_stats, lambda s: s.goals == 0),
                        "current_ga_drought_matches": _tail_streak(p_stats, lambda s: (s.goals + s.assists) == 0),
                    }
                )
            return {"metric": valid_metric, "view": "streaks", "players": results}

        # form_swing: compare recent <= 2 matches vs earlier baseline
        swings: List[Dict[str, Any]] = []
        for p in target_players:
            p_stats = snapshot.stats_by_user.get(p.id, [])
            if len(p_stats) < 2:
                continue
            split_idx = max(1, len(p_stats) - 2)
            early = p_stats[:split_idx]
            recent = p_stats[split_idx:]
            early_avg = round(sum(s.total_points for s in early) / len(early), 2)
            recent_avg = round(sum(s.total_points for s in recent) / len(recent), 2)
            swings.append(
                {
                    "name": p.name,
                    "early_matches": len(early),
                    "early_avg_points": early_avg,
                    "recent_matches": len(recent),
                    "recent_avg_points": recent_avg,
                    "points_avg_delta": round(recent_avg - early_avg, 2),
                    "recent_goals": sum(s.goals for s in recent),
                    "recent_assists": sum(s.assists for s in recent),
                }
            )
        swings.sort(key=lambda x: -abs(x["points_avg_delta"]))
        return {"metric": valid_metric, "view": "form_swing", "players": swings}
