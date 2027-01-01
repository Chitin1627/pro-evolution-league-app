"""Duo chemistry (carry/passenger), opponent splits, and 'Without Player' simulation tools."""

from dataclasses import replace
from typing import Any, Dict, List

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.db.standings_math import compute_standings


def query_splits_and_chemistry(
    snapshot: SeasonSnapshot,
    entity_type: str,
    entity_id: int,
    mode: str = "duo_chemistry",
) -> Dict[str, Any]:
    """
    Inspect duo carry/passenger balance or opponent-by-opponent splits.
    - entity_type: 'team' | 'player'
    - mode: 'duo_chemistry' (for teams) | 'by_opponent' (for teams or players)
    """
    etype = entity_type.strip().lower()
    if mode == "duo_chemistry":
        resolved_team_id = (
            snapshot.player_to_team_id.get(entity_id)
            if etype == "player"
            else entity_id
        )
        team = snapshot.teams_by_id.get(resolved_team_id) if resolved_team_id is not None else None
        if team is None:
            return {"error": f"Unknown team for entity_type={entity_type}, entity_id={entity_id}"}

        p1 = snapshot.players_by_id.get(team.player1_id)
        p2 = snapshot.players_by_id.get(team.player2_id)
        p1_stats = snapshot.stats_by_user.get(team.player1_id, [])
        p2_stats = snapshot.stats_by_user.get(team.player2_id, [])

        def _agg(stats_list: List[Any], name: str) -> Dict[str, Any]:
            mp = len(stats_list)
            pts = sum(s.total_points for s in stats_list)
            gls = sum(s.goals for s in stats_list)
            ast = sum(s.assists for s in stats_list)
            return {
                "name": name,
                "matches_played": mp,
                "total_points": pts,
                "goals": gls,
                "assists": ast,
                "avg_points": round(pts / mp, 2) if mp > 0 else 0.0,
            }

        a = _agg(p1_stats, p1.name if p1 else "Unknown")
        b = _agg(p2_stats, p2.name if p2 else "Unknown")
        tot_pts = a["total_points"] + b["total_points"]
        tot_ga = a["goals"] + a["assists"] + b["goals"] + b["assists"]

        a["points_share_pct"] = round((a["total_points"] / tot_pts) * 100, 1) if tot_pts else 50.0
        b["points_share_pct"] = round((b["total_points"] / tot_pts) * 100, 1) if tot_pts else 50.0
        a["ga_share_pct"] = round(((a["goals"] + a["assists"]) / tot_ga) * 100, 1) if tot_ga else 50.0
        b["ga_share_pct"] = round(((b["goals"] + b["assists"]) / tot_ga) * 100, 1) if tot_ga else 50.0

        return {
            "team_name": team.name,
            "mode": "duo_chemistry",
            "player1": a,
            "player2": b,
        }

    # by_opponent splits (Bogey Team vs Favorite Statpad Victim)
    if etype == "player":
        player = snapshot.players_by_id.get(entity_id)
        own_tid = snapshot.player_to_team_id.get(entity_id)
        if player is None or own_tid is None:
            return {"error": f"Unknown player user_id={entity_id}"}

        splits: Dict[int, Dict[str, Any]] = {}
        for m in snapshot.accepted_matches:
            if snapshot.is_forfeit_match(m.id):
                continue
            if own_tid not in (m.home_team_id, m.away_team_id):
                continue
            opp_id = m.away_team_id if m.home_team_id == own_tid else m.home_team_id
            opp_team = snapshot.teams_by_id.get(opp_id)
            if opp_id not in splits:
                splits[opp_id] = {
                    "opponent_name": opp_team.name if opp_team else "Unknown",
                    "matches": 0,
                    "goals": 0,
                    "assists": 0,
                    "total_points": 0,
                }
            for st in snapshot.stats_by_match.get(m.id, []):
                if st.user_id == entity_id:
                    splits[opp_id]["matches"] += 1
                    splits[opp_id]["goals"] += st.goals
                    splits[opp_id]["assists"] += st.assists
                    splits[opp_id]["total_points"] += st.total_points

        rows = list(splits.values())
        for r in rows:
            r["avg_points"] = round(r["total_points"] / r["matches"], 2) if r["matches"] else 0.0
        rows.sort(key=lambda r: (-r["avg_points"], -r["goals"]))
        return {
            "entity_type": "player",
            "name": player.name,
            "mode": "by_opponent",
            "splits": rows,
        }

    # Team by_opponent splits
    team = snapshot.teams_by_id.get(entity_id)
    if team is None:
        return {"error": f"Unknown team_id={entity_id}"}

    t_splits: Dict[int, Dict[str, Any]] = {}
    for m in snapshot.official_matches:
        if entity_id not in (m.home_team_id, m.away_team_id):
            continue
        if m.home_score is None or m.away_score is None:
            continue
        opp_id = m.away_team_id if m.home_team_id == entity_id else m.home_team_id
        opp = snapshot.teams_by_id.get(opp_id)
        if opp_id not in t_splits:
            t_splits[opp_id] = {
                "opponent_name": opp.name if opp else "Unknown",
                "played": 0,
                "won": 0,
                "drawn": 0,
                "lost": 0,
                "goals_for": 0,
                "goals_against": 0,
            }
        gf, ga = (m.home_score, m.away_score) if m.home_team_id == entity_id else (m.away_score, m.home_score)
        row = t_splits[opp_id]
        row["played"] += 1
        row["goals_for"] += gf
        row["goals_against"] += ga
        if gf > ga:
            row["won"] += 1
        elif gf < ga:
            row["lost"] += 1
        else:
            row["drawn"] += 1

    return {
        "entity_type": "team",
        "team_name": team.name,
        "mode": "by_opponent",
        "splits": list(t_splits.values()),
    }


def simulate_without_player(
    snapshot: SeasonSnapshot,
    user_id: int,
    remove_stat: str = "goals",
) -> Dict[str, Any]:
    """
    Simulate removing a player's goals (or goals+assists) from their team's accepted
    matches and recompute the 5-tier standings to measure how vital they are.
    - remove_stat: 'goals' | 'goal_contributions'
    """
    player = snapshot.players_by_id.get(user_id)
    team_id = snapshot.player_to_team_id.get(user_id)
    if player is None or team_id is None:
        return {"error": f"Unknown player user_id={user_id}"}

    actual_table = snapshot.latest_standings
    actual_row = next((r for r in actual_table if r["team_id"] == team_id), None)

    include_assists = remove_stat == "goal_contributions"
    modified_matches = []
    removed_total = 0

    for m in snapshot.official_matches:
        if m.status != "accepted" or m.home_score is None or m.away_score is None:
            modified_matches.append(m)
            continue

        p_stat = next(
            (st for st in snapshot.stats_by_match.get(m.id, []) if st.user_id == user_id),
            None,
        )
        if p_stat is None:
            modified_matches.append(m)
            continue

        deduct = p_stat.goals + (p_stat.assists if include_assists else 0)
        removed_total += deduct
        if m.home_team_id == team_id:
            modified_matches.append(
                replace(m, home_score=max(0, m.home_score - deduct))
            )
        elif m.away_team_id == team_id:
            modified_matches.append(
                replace(m, away_score=max(0, m.away_score - deduct))
            )
        else:
            modified_matches.append(m)

    sim_table = compute_standings(
        snapshot.teams, modified_matches, snapshot.players_by_id
    )
    sim_row = next((r for r in sim_table if r["team_id"] == team_id), None)

    rivals_helped = []
    actual_pos_map = {r["team_id"]: r for r in actual_table}
    for sr in sim_table:
        if sr["team_id"] == team_id:
            continue
        ar = actual_pos_map[sr["team_id"]]
        pts_gained = sr["points"] - ar["points"]
        pos_gained = ar["position"] - sr["position"]
        if pts_gained > 0 or pos_gained > 0:
            rivals_helped.append(
                {
                    "team_name": sr["team_name"],
                    "points_gained": pts_gained,
                    "positions_gained": pos_gained,
                }
            )

    return {
        "player": player.name,
        "team": snapshot.teams_by_id[team_id].name,
        "remove_stat": remove_stat,
        "contributions_removed": removed_total,
        "actual_position": actual_row["position"] if actual_row else None,
        "actual_points": actual_row["points"] if actual_row else None,
        "simulated_position": sim_row["position"] if sim_row else None,
        "simulated_points": sim_row["points"] if sim_row else None,
        "points_lost": (actual_row["points"] - sim_row["points"]) if (actual_row and sim_row) else 0,
        "rivals_benefiting": rivals_helped,
    }
