from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import get_system_settings_model, require_user_or_bot, resolve_season_id
from app.cache import get_cached, set_cached
from app.database import get_db
from app.models import Match, Season, Team, User
from app.schemas import (
    PlayerLeaderboardRowOut,
    SeasonOut,
    StandingRowOut,
    SystemSettingsOut,
)
from app.services.scheduler import enforce_expired_match_deadlines_if_needed
from app.services.standings import calculate_mvp_leaderboard, calculate_standings

router = APIRouter(prefix="/api", tags=["Standings & Public State"])


@router.get("/settings/public", response_model=SystemSettingsOut)
def get_public_system_settings(db: Session = Depends(get_db)):
    """Return global phase toggles, active season metadata, and stat tracking settings."""
    return get_system_settings_model(db)


@router.get("/seasons", response_model=List[SeasonOut])
def list_seasons(
    _: Optional[User] = Depends(require_user_or_bot),
    db: Session = Depends(get_db),
):
    """Return all seasons (newest first) with team and match counts for the season switcher."""
    seasons = db.query(Season).order_by(Season.season_number.desc()).all()
    team_counts: Dict[int, int] = dict(
        db.query(Team.season_id, func.count(Team.id)).group_by(Team.season_id).all()
    )
    match_counts: Dict[int, int] = dict(
        db.query(Match.season_id, func.count(Match.id)).group_by(Match.season_id).all()
    )
    return [
        SeasonOut(
            id=s.id,
            season_number=s.season_number,
            name=s.name,
            is_active=s.is_active,
            started_at=s.started_at,
            ended_at=s.ended_at,
            team_count=int(team_counts.get(s.id, 0)),
            match_count=int(match_counts.get(s.id, 0)),
        )
        for s in seasons
    ]


@router.get("/standings", response_model=List[StandingRowOut])
def get_league_standings(
    season_id: Optional[int] = Query(default=None),
    _: Optional[User] = Depends(require_user_or_bot),
    db: Session = Depends(get_db),
):
    """
    Return the Premier League-style standings table (Played, Won, Drawn, Lost,
    GF, GA, GD, Points) with GD and Head-to-Head tie-breakers for the requested (or active) season.
    """
    enforce_expired_match_deadlines_if_needed(db)
    sid = resolve_season_id(db, season_id)
    cache_key = f"standings:{sid}"
    hit, cached, ver = get_cached(cache_key)
    if hit:
        return cached

    rows = calculate_standings(db, season_id=sid)
    set_cached(cache_key, rows, ver)
    return rows


@router.get("/stats/leaderboard", response_model=List[PlayerLeaderboardRowOut])
def get_player_mvp_leaderboard(
    season_id: Optional[int] = Query(default=None),
    _: Optional[User] = Depends(require_user_or_bot),
    db: Session = Depends(get_db),
):
    """
    Return the individual human player MVP leaderboard tracking Total Points,
    Goals, Assists, Matches Played, and Average Points for the requested (or active) season.
    """
    sid = resolve_season_id(db, season_id)
    cache_key = f"leaderboard:{sid}"
    hit, cached, ver = get_cached(cache_key)
    if hit:
        return cached

    rows = calculate_mvp_leaderboard(db, season_id=sid)
    set_cached(cache_key, rows, ver)
    return rows

