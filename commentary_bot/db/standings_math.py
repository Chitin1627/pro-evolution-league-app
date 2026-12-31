"""Standalone 5-tier Premier League standings and H2H mini-league tiebreaker calculator."""

from collections import defaultdict
from functools import cmp_to_key
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from commentary_bot.db.league_reader import MatchRecord, PlayerRecord, TeamRecord


def compute_standings(
    teams: Iterable[TeamRecord],
    official_matches: Iterable[MatchRecord],
    players_by_id: Optional[Dict[int, PlayerRecord]] = None,
) -> List[Dict[str, Any]]:
    """
    Exact 5-tier Premier League standings calculation matching `app/services/standings.py`:
    1. Points descending
    2. Goal Difference descending
    3. Head-to-Head mini-league among tied group (H2H Points, H2H GD, H2H GF)
    4. Overall Goals For descending
    5. Team Name ascending
    """
    players_by_id = players_by_id or {}
    stats: Dict[int, Dict[str, Any]] = {}

    for t in teams:
        p1 = players_by_id.get(t.player1_id)
        p2 = players_by_id.get(t.player2_id)
        stats[t.id] = {
            "team_id": t.id,
            "team_name": t.name,
            "leader_id": t.leader_id,
            "player1_id": t.player1_id,
            "player2_id": t.player2_id,
            "members": [
                p1.name if p1 else "Unknown",
                p2.name if p2 else "Unknown",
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

    valid_matches: List[MatchRecord] = []
    for m in official_matches:
        if m.home_score is None or m.away_score is None:
            continue
        if m.home_team_id not in stats or m.away_team_id not in stats:
            continue
        valid_matches.append(m)

        h = stats[m.home_team_id]
        a = stats[m.away_team_id]
        hs, as_ = m.home_score, m.away_score

        h["played"] += 1
        a["played"] += 1
        h["goals_for"] += hs
        h["goals_against"] += as_
        a["goals_for"] += as_
        a["goals_against"] += hs

        if hs > as_:
            h["won"] += 1
            h["points"] += 3
            a["lost"] += 1
        elif hs < as_:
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

    # Group teams tied on (points, goal_difference) for Tier 3 H2H mini-league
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

        for m in valid_matches:
            if m.home_team_id in tied_group and m.away_team_id in tied_group:
                assert m.home_score is not None and m.away_score is not None
                hs, as_ = m.home_score, m.away_score
                mini_gf[m.home_team_id] += hs
                mini_ga[m.home_team_id] += as_
                mini_gf[m.away_team_id] += as_
                mini_ga[m.away_team_id] += hs
                if hs > as_:
                    mini_pts[m.home_team_id] += 3
                elif hs < as_:
                    mini_pts[m.away_team_id] += 3
                else:
                    mini_pts[m.home_team_id] += 1
                    mini_pts[m.away_team_id] += 1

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
