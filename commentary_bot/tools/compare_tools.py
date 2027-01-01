"""Side-by-side Player vs Player and Team vs Team comparison tools."""

from typing import Any, Dict, List

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.tools.split_tools import query_splits_and_chemistry


def _player_summary(snapshot: SeasonSnapshot, user_id: int) -> Dict[str, Any]:
    player = snapshot.players_by_id[user_id]
    tid = snapshot.player_to_team_id.get(user_id)
    team = snapshot.teams_by_id.get(tid) if tid is not None else None

    latest_mw = snapshot.max_official_mw
    pt_rows = snapshot.player_timeline.get(latest_mw, [])
    rank_by_points = None
    for idx, row in enumerate(
        sorted(pt_rows, key=lambda r: (-r["total_points"], -r["goals"], -r["assists"])),
        start=1,
    ):
        if row["user_id"] == user_id:
            rank_by_points = idx
            break

    stats = list(snapshot.stats_by_user.get(user_id, []))
    stats.sort(
        key=lambda s: (
            snapshot.matches_by_id[s.match_id].matchweek if s.match_id in snapshot.matches_by_id else 0,
            s.match_id,
        )
    )
    mp = len(stats)
    pts = sum(s.total_points for s in stats)
    gls = sum(s.goals for s in stats)
    ast = sum(s.assists for s in stats)
    ga = gls + ast
    pts_list = [s.total_points for s in stats]

    recent = [
        {
            "matchweek": (
                snapshot.matches_by_id[s.match_id].matchweek
                if s.match_id in snapshot.matches_by_id
                else None
            ),
            "points": s.total_points,
            "goals": s.goals,
            "assists": s.assists,
        }
        for s in stats[-3:]
    ]

    return {
        "player_name": player.name,
        "efootball_username": player.efootball_username,
        "team_name": team.name if team else "Unknown",
        "rank_by_points": rank_by_points,
        "matches_played": mp,
        "total_points": pts,
        "avg_points": round(pts / mp, 2) if mp else 0.0,
        "goals": gls,
        "assists": ast,
        "goal_contributions": ga,
        "goals_per_match": round(gls / mp, 2) if mp else 0.0,
        "assists_per_match": round(ast / mp, 2) if mp else 0.0,
        "best_match_points": max(pts_list) if pts_list else 0,
        "worst_match_points": min(pts_list) if pts_list else 0,
        "last_3_matches": recent,
    }


def compare_players(
    snapshot: SeasonSnapshot,
    user_id_1: int,
    user_id_2: int,
) -> Dict[str, Any]:
    """Side-by-side comparison of two players across totals, averages, recent form, and direct H2H."""
    if user_id_1 not in snapshot.players_by_id:
        return {"error": f"Unknown player user_id={user_id_1}"}
    if user_id_2 not in snapshot.players_by_id:
        return {"error": f"Unknown player user_id={user_id_2}"}
    if user_id_1 == user_id_2:
        return {"error": "Cannot compare a player with themselves; pass two different players."}

    p1 = _player_summary(snapshot, user_id_1)
    p2 = _player_summary(snapshot, user_id_2)

    tid1 = snapshot.player_to_team_id.get(user_id_1)
    tid2 = snapshot.player_to_team_id.get(user_id_2)
    same_team = tid1 is not None and tid1 == tid2

    h2h_matches: List[Dict[str, Any]] = []
    if not same_team and tid1 is not None and tid2 is not None:
        for m in snapshot.accepted_matches:
            if snapshot.is_forfeit_match(m.id):
                continue
            if {m.home_team_id, m.away_team_id} == {tid1, tid2}:
                st_map = {st.user_id: st for st in snapshot.stats_by_match.get(m.id, [])}
                s1 = st_map.get(user_id_1)
                s2 = st_map.get(user_id_2)
                ht = snapshot.teams_by_id.get(m.home_team_id)
                at = snapshot.teams_by_id.get(m.away_team_id)
                h2h_matches.append(
                    {
                        "matchweek": m.matchweek,
                        "scoreline": f"{ht.name if ht else '?'} {m.home_score}-{m.away_score} {at.name if at else '?'}",
                        p1["player_name"]: {
                            "points": s1.total_points if s1 else 0,
                            "goals": s1.goals if s1 else 0,
                            "assists": s1.assists if s1 else 0,
                        },
                        p2["player_name"]: {
                            "points": s2.total_points if s2 else 0,
                            "goals": s2.goals if s2 else 0,
                            "assists": s2.assists if s2 else 0,
                        },
                    }
                )

    deltas: Dict[str, Any] = {
        "total_points_diff": p1["total_points"] - p2["total_points"],
        "avg_points_diff": round(p1["avg_points"] - p2["avg_points"], 2),
        "goals_diff": p1["goals"] - p2["goals"],
        "assists_diff": p1["assists"] - p2["assists"],
        "goal_contributions_diff": p1["goal_contributions"] - p2["goal_contributions"],
    }
    if p1["rank_by_points"] is not None and p2["rank_by_points"] is not None:
        deltas["rank_diff"] = p1["rank_by_points"] - p2["rank_by_points"]

    result: Dict[str, Any] = {
        "same_team": same_team,
        "player1": p1,
        "player2": p2,
        "deltas_p1_minus_p2": deltas,
    }
    if same_team and tid1 is not None:
        result["duo_chemistry"] = query_splits_and_chemistry(
            snapshot, entity_type="team", entity_id=tid1, mode="duo_chemistry"
        )
    else:
        result["direct_h2h_matches"] = h2h_matches

    return result


def compare_teams(
    snapshot: SeasonSnapshot,
    team_id_1: int,
    team_id_2: int,
) -> Dict[str, Any]:
    """Side-by-side comparison of two teams across standings, attack/defense, form, duo split, and H2H."""
    if team_id_1 not in snapshot.teams_by_id:
        return {"error": f"Unknown team_id={team_id_1}"}
    if team_id_2 not in snapshot.teams_by_id:
        return {"error": f"Unknown team_id={team_id_2}"}
    if team_id_1 == team_id_2:
        return {"error": "Cannot compare a team with itself; pass two different teams."}

    standings_by_tid = {row["team_id"]: row for row in snapshot.latest_standings}

    def _team_block(tid: int) -> Dict[str, Any]:
        team = snapshot.teams_by_id[tid]
        row = standings_by_tid.get(tid, {})
        played = int(row.get("played", 0))
        won = int(row.get("won", 0))
        drawn = int(row.get("drawn", 0))
        lost = int(row.get("lost", 0))
        gf = int(row.get("goals_for", 0))
        ga = int(row.get("goals_against", 0))
        duo = query_splits_and_chemistry(snapshot, entity_type="team", entity_id=tid, mode="duo_chemistry")
        return {
            "team_name": team.name,
            "position": row.get("position"),
            "played": played,
            "won": won,
            "drawn": drawn,
            "lost": lost,
            "points": int(row.get("points", 0)),
            "goals_for": gf,
            "goals_against": ga,
            "goal_difference": int(row.get("goal_difference", gf - ga)),
            "win_rate_pct": round((won / played) * 100, 1) if played else 0.0,
            "draw_rate_pct": round((drawn / played) * 100, 1) if played else 0.0,
            "recent_form": snapshot.team_recent_form(tid),
            "duo_split": {
                "player1": duo.get("player1"),
                "player2": duo.get("player2"),
            },
        }

    t1 = _team_block(team_id_1)
    t2 = _team_block(team_id_2)

    h2h_results: List[Dict[str, Any]] = []
    t1_wins = 0
    t2_wins = 0
    draws = 0
    t1_goals = 0
    t2_goals = 0

    for m in snapshot.official_matches:
        if {m.home_team_id, m.away_team_id} != {team_id_1, team_id_2}:
            continue
        if m.home_score is None or m.away_score is None:
            continue
        g1, g2 = (m.home_score, m.away_score) if m.home_team_id == team_id_1 else (m.away_score, m.home_score)
        t1_goals += g1
        t2_goals += g2
        if g1 > g2:
            t1_wins += 1
        elif g2 > g1:
            t2_wins += 1
        else:
            draws += 1
        ht = snapshot.teams_by_id.get(m.home_team_id)
        at = snapshot.teams_by_id.get(m.away_team_id)
        h2h_results.append(
            {
                "matchweek": m.matchweek,
                "status": m.status,
                "scoreline": f"{ht.name if ht else '?'} {m.home_score}-{m.away_score} {at.name if at else '?'}",
            }
        )

    deltas: Dict[str, Any] = {
        "points_diff": t1["points"] - t2["points"],
        "gd_diff": t1["goal_difference"] - t2["goal_difference"],
        "goals_for_diff": t1["goals_for"] - t2["goals_for"],
        "goals_against_diff": t1["goals_against"] - t2["goals_against"],
    }
    if t1["position"] is not None and t2["position"] is not None:
        deltas["position_diff"] = t1["position"] - t2["position"]

    return {
        "team1": t1,
        "team2": t2,
        "deltas_t1_minus_t2": deltas,
        "head_to_head": {
            "played": len(h2h_results),
            f"{t1['team_name']}_wins": t1_wins,
            "draws": draws,
            f"{t2['team_name']}_wins": t2_wins,
            f"{t1['team_name']}_goals": t1_goals,
            f"{t2['team_name']}_goals": t2_goals,
            "matches": h2h_results,
        },
    }
