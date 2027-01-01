"""Flexible match, box score, upcoming fixture, and H2H tools over SeasonSnapshot."""

from typing import Any, Dict, List, Optional

from commentary_bot.db.snapshot import SeasonSnapshot


def query_matches_and_h2h(
    snapshot: SeasonSnapshot,
    matchweek: Optional[int] = None,
    team_id: Optional[int] = None,
    opponent_id: Optional[int] = None,
    status: Optional[str] = None,
    include_box_score: bool = True,
) -> Dict[str, Any]:
    """
    Query fixtures/results with optional filters (`matchweek`, `team_id`, `opponent_id`, `status`).
    When both `team_id` and `opponent_id` are supplied, also returns aggregated H2H record.
    """
    filtered = []
    for m in snapshot.matches:
        if matchweek is not None and m.matchweek != matchweek:
            continue
        if status is not None and m.status != status.strip().lower():
            continue
        if team_id is not None and opponent_id is not None:
            pair = {m.home_team_id, m.away_team_id}
            if pair != {team_id, opponent_id}:
                continue
        elif team_id is not None:
            if team_id not in (m.home_team_id, m.away_team_id):
                continue
        elif opponent_id is not None:
            if opponent_id not in (m.home_team_id, m.away_team_id):
                continue
        filtered.append(m)

    serialized: List[Dict[str, Any]] = []
    for m in filtered:
        ht = snapshot.teams_by_id.get(m.home_team_id)
        at = snapshot.teams_by_id.get(m.away_team_id)
        entry: Dict[str, Any] = {
            "matchweek": m.matchweek,
            "home_team": ht.name if ht else "Unknown",
            "away_team": at.name if at else "Unknown",
            "home_score": m.home_score,
            "away_score": m.away_score,
            "status": m.status,
            "deadline": m.deadline.isoformat() if m.deadline else None,
        }
        is_forfeit = snapshot.is_forfeit_match(m.id)
        if is_forfeit and m.home_score is not None and m.away_score is not None:
            winner_t, loser_t = (ht, at) if m.home_score > m.away_score else (at, ht)
            entry["forfeit"] = True
            entry["forfeiting_team"] = loser_t.name if loser_t else "Unknown"
            entry["winner_by_forfeit"] = winner_t.name if winner_t else "Unknown"
            entry["note"] = (
                "Admin 3-0 forfeit/walkover — zero stats recorded for both sides. "
                "Do NOT claim players had 0 MVP points or played badly; mock the forfeiting team creatively for failing to turn up."
            )
        elif include_box_score and m.status == "accepted":
            box = []
            for st in snapshot.stats_by_match.get(m.id, []):
                p = snapshot.players_by_id.get(st.user_id)
                tid = snapshot.player_to_team_id.get(st.user_id)
                t = snapshot.teams_by_id.get(tid) if tid else None
                box.append(
                    {
                        "player": p.name if p else "Unknown",
                        "team": t.name if t else None,
                        "total_points": st.total_points,
                        "goals": st.goals,
                        "assists": st.assists,
                    }
                )
            entry["box_score"] = box
        serialized.append(entry)

    result: Dict[str, Any] = {
        "count": len(serialized),
        "matches": serialized,
    }

    if team_id is not None and opponent_id is not None:
        ta = snapshot.teams_by_id.get(team_id)
        tb = snapshot.teams_by_id.get(opponent_id)
        a_wins = b_wins = draws = a_gf = b_gf = 0
        h2h_players: Dict[int, Dict[str, Any]] = {}
        for m in filtered:
            if m.status not in ("accepted", "auto_drawn"):
                continue
            if m.home_score is None or m.away_score is None:
                continue
            if m.home_team_id == team_id:
                sa, sb = m.home_score, m.away_score
            else:
                sa, sb = m.away_score, m.home_score
            a_gf += sa
            b_gf += sb
            if sa > sb:
                a_wins += 1
            elif sb > sa:
                b_wins += 1
            else:
                draws += 1

            if m.status == "accepted":
                for st in snapshot.stats_by_match.get(m.id, []):
                    if st.user_id not in h2h_players:
                        p = snapshot.players_by_id.get(st.user_id)
                        tid = snapshot.player_to_team_id.get(st.user_id)
                        t = snapshot.teams_by_id.get(tid) if tid else None
                        h2h_players[st.user_id] = {
                            "player": p.name if p else "Unknown",
                            "team": t.name if t else None,
                            "goals": 0,
                            "assists": 0,
                            "total_points": 0,
                        }
                    h2h_players[st.user_id]["goals"] += st.goals
                    h2h_players[st.user_id]["assists"] += st.assists
                    h2h_players[st.user_id]["total_points"] += st.total_points

        top_h2h = sorted(
            h2h_players.values(),
            key=lambda r: (-r["total_points"], -r["goals"], -r["assists"]),
        )
        result["h2h_summary"] = {
            "team_a": ta.name if ta else str(team_id),
            "team_b": tb.name if tb else str(opponent_id),
            "team_a_wins": a_wins,
            "team_b_wins": b_wins,
            "draws": draws,
            "team_a_goals": a_gf,
            "team_b_goals": b_gf,
            "player_performances": top_h2h,
        }

    return result
