from typing import Dict, List, Optional
from sqlalchemy.orm import Session

from app.models import Match
from app.schemas import MatchOut, PlayerStatOut, UserPublicOut


def serialize_match(
    db: Session,
    match: Match,
    user_team_lookup: Optional[Dict[int, int]] = None,
) -> MatchOut:
    """Serialize a Match ORM instance with team rosters and individual player stats."""
    home_team = match.home_team
    away_team = match.away_team

    if user_team_lookup is None:
        user_team_lookup = {
            home_team.player1_id: home_team.id,
            home_team.player2_id: home_team.id,
            away_team.player1_id: away_team.id,
            away_team.player2_id: away_team.id,
        }

    home_players = [
        UserPublicOut.model_validate(home_team.player1),
        UserPublicOut.model_validate(home_team.player2),
    ]
    away_players = [
        UserPublicOut.model_validate(away_team.player1),
        UserPublicOut.model_validate(away_team.player2),
    ]

    stats_out: List[PlayerStatOut] = []
    for st in match.player_stats:
        stats_out.append(
            PlayerStatOut(
                id=st.id,
                user_id=st.user_id,
                user_name=st.user.name if st.user else f"User #{st.user_id}",
                efootball_username=st.user.efootball_username if st.user else "",
                team_id=user_team_lookup.get(st.user_id),
                total_points=st.total_points,
                goals=st.goals,
                assists=st.assists,
            )
        )

    return MatchOut(
        id=match.id,
        season_id=match.season_id,
        matchweek=match.matchweek,
        home_team_id=match.home_team_id,
        home_team_name=home_team.name,
        away_team_id=match.away_team_id,
        away_team_name=away_team.name,
        home_score=match.home_score,
        away_score=match.away_score,
        status=match.status,
        deadline=match.deadline,
        submitted_at=match.submitted_at,
        verified_at=match.verified_at,
        home_players=home_players,
        away_players=away_players,
        player_stats=stats_out,
    )
