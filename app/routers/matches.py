from datetime import datetime, timezone
from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.auth import (
    get_active_season,
    get_current_user,
    get_system_settings_model,
    get_user_team,
    require_user_or_bot,
    resolve_season_id,
)
from app.cache import get_cached, invalidate_prefix, set_cached
from app.database import get_db
from app.models import Match, MatchStat, MatchStatus, Team, User
from app.schemas import (
    MatchOut,
    MatchSubmitIn,
    MatchVerifyIn,
    PlayerStatOut,
    UserPublicOut,
)
from app.serializers import serialize_match
from app.services.bot_webhook import (
    emit_match_accepted,
    emit_match_disputed,
    emit_match_submitted,
    emit_matchweek_complete_if_done,
)
from app.services.scheduler import (
    BUFFER_DAYS,
    enforce_expired_match_deadlines_if_needed,
    is_within_match_edit_window,
)

router = APIRouter(prefix="/api/matches", tags=["Matches"])


@router.get("", response_model=List[MatchOut])
def list_all_matches(
    season_id: Optional[int] = Query(default=None),
    matchweek: Optional[int] = Query(default=None),
    status_filter: Optional[MatchStatus] = Query(default=None, alias="status"),
    _: Optional[User] = Depends(require_user_or_bot),
    db: Session = Depends(get_db),
):
    """
    Return the requested (or active) season's fixtures separated or filtered by matchweek.
    Automatically enforces expired deadlines on the active season's pending matches.
    """
    enforce_expired_match_deadlines_if_needed(db)
    sid = resolve_season_id(db, season_id)

    mw_key = str(matchweek) if matchweek is not None else "all"
    status_key = status_filter.value if status_filter is not None else "all"
    cache_key = f"matches:{sid}:{mw_key}:{status_key}"

    hit, cached, ver = get_cached(cache_key)
    if hit:
        return cached

    query = db.query(Match).filter(Match.season_id == sid)
    if matchweek is not None:
        query = query.filter(Match.matchweek == matchweek)
    if status_filter is not None:
        query = query.filter(Match.status == status_filter)

    matches = query.order_by(Match.matchweek.asc(), Match.id.asc()).all()

    teams = db.query(Team).filter(Team.season_id == sid).all()
    user_team_lookup: Dict[int, int] = {}
    for t in teams:
        user_team_lookup[t.player1_id] = t.id
        user_team_lookup[t.player2_id] = t.id

    result = [serialize_match(db, m, user_team_lookup) for m in matches]
    set_cached(cache_key, result, ver)
    return result


@router.get("/my-current", response_model=List[MatchOut])
def get_my_current_matches(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Return the active season's current matchweek fixtures involving the authenticated
    user's team, plus any unverified (submitted/disputed) fixtures from earlier matchweeks.
    """
    enforce_expired_match_deadlines_if_needed(db)
    active_season = get_active_season(db)
    team = get_user_team(db, current_user.id, season_id=active_season.id)
    if not team:
        return []

    cache_key = f"my_current:{active_season.id}:{team.id}"
    hit, cached, ver = get_cached(cache_key)
    if hit:
        return cached

    sys_settings = get_system_settings_model(db)
    current_mw = sys_settings.current_matchweek
    now = datetime.now(timezone.utc)
    prev_mw = current_mw - 1

    candidate_filters = [
        Match.matchweek == current_mw,
        Match.status.in_([MatchStatus.SUBMITTED, MatchStatus.DISPUTED]),
    ]
    if prev_mw >= 1:
        candidate_filters.append(Match.matchweek == prev_mw)

    matches = (
        db.query(Match)
        .filter(
            Match.season_id == active_season.id,
            or_(Match.home_team_id == team.id, Match.away_team_id == team.id),
            or_(*candidate_filters),
        )
        .order_by(Match.matchweek.asc(), Match.id.asc())
        .all()
    )

    visible_matches = [
        m
        for m in matches
        if m.matchweek == current_mw
        or m.status in (MatchStatus.SUBMITTED, MatchStatus.DISPUTED)
        or (
            m.matchweek == prev_mw
            and m.status != MatchStatus.AUTO_DRAWN
            and is_within_match_edit_window(m, now=now)
        )
    ]

    result = [serialize_match(db, m) for m in visible_matches]
    set_cached(cache_key, result, ver)
    return result


@router.post("/{match_id}/submit", response_model=MatchOut)
def submit_match_score(
    match_id: int,
    payload: MatchSubmitIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Home team submits the match score and individual player stats (Total Points, Goals, Assists).
    Transitions match status from PENDING (or DISPUTED) to SUBMITTED for Away team verification.
    """
    enforce_expired_match_deadlines_if_needed(db)
    sys_settings = get_system_settings_model(db)
    if not sys_settings.season_live and not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Season is not currently live for score submissions.",
        )

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Match not found."
        )

    active_season = get_active_season(db)
    if match.season_id != active_season.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot submit scores for an archived season match.",
        )

    user_team = get_user_team(db, current_user.id, season_id=active_season.id)
    if not user_team or user_team.id != match.home_team_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only members of the Home team can submit the match score.",
        )

    if match.status not in (
        MatchStatus.PENDING,
        MatchStatus.SUBMITTED,
        MatchStatus.ACCEPTED,
        MatchStatus.DISPUTED,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot submit score for a match in '{match.status.value}' status.",
        )

    if not is_within_match_edit_window(match):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"The {BUFFER_DAYS}-day buffer window for submitting or editing this matchweek's scores has closed.",
        )

    valid_player_ids = {
        match.home_team.player1_id,
        match.home_team.player2_id,
        match.away_team.player1_id,
        match.away_team.player2_id,
    }

    for st in payload.player_stats:
        if st.user_id not in valid_player_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"User ID {st.user_id} is not a participant in this match.",
            )

    was_already_submitted = match.status in (
        MatchStatus.SUBMITTED,
        MatchStatus.ACCEPTED,
        MatchStatus.DISPUTED,
    )
    match.home_score = payload.home_score
    match.away_score = payload.away_score
    match.status = MatchStatus.SUBMITTED
    match.submitted_at = datetime.now(timezone.utc)
    match.verified_at = None

    # Replace any previous temporary stats for this match
    db.query(MatchStat).filter(MatchStat.match_id == match.id).delete()
    db.flush()

    submitted_stat_map = {st.user_id: st for st in payload.player_stats}
    for pid in sorted(valid_player_ids):
        st_in = submitted_stat_map.get(pid)
        db.add(
            MatchStat(
                season_id=match.season_id,
                match_id=match.id,
                user_id=pid,
                total_points=(st_in.total_points if st_in and sys_settings.track_points else 0),
                goals=(st_in.goals if st_in and sys_settings.track_goals else 0),
                assists=(st_in.assists if st_in and sys_settings.track_assists else 0),
            )
        )

    db.commit()
    db.refresh(match)
    invalidate_prefix("matches:", "my_current:", "standings:", "leaderboard:")
    match_out = serialize_match(db, match)
    emit_match_submitted(db, match_out, is_update=was_already_submitted)
    return match_out


@router.post("/{match_id}/verify", response_model=MatchOut)
def verify_match_score(
    match_id: int,
    payload: MatchVerifyIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Away team logs in to either 'accept' or 'dispute' a submitted match score.
    - If accepted: status updates to ACCEPTED and standings/leaderboards immediately reflect the result.
    - If disputed: status updates to DISPUTED and is flagged on the Admin Dashboard.
    """
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Match not found."
        )

    active_season = get_active_season(db)
    if match.season_id != active_season.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot verify or dispute an archived season match.",
        )

    user_team = get_user_team(db, current_user.id, season_id=active_season.id)
    if not user_team or user_team.id != match.away_team_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only members of the Away team can verify or dispute this score.",
        )

    if match.status != MatchStatus.SUBMITTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Match must be in 'submitted' status to verify (current: '{match.status.value}').",
        )

    now = datetime.now(timezone.utc)
    if payload.action == "accept":
        match.status = MatchStatus.ACCEPTED
        match.verified_at = now
    else:
        match.status = MatchStatus.DISPUTED
        match.verified_at = now

    db.commit()
    db.refresh(match)
    invalidate_prefix("standings:", "leaderboard:", "matches:", "my_current:")
    match_out = serialize_match(db, match)
    if payload.action == "accept":
        emit_match_accepted(db, match_out, is_update=False)
        emit_matchweek_complete_if_done(db, match.matchweek)
    else:
        emit_match_disputed(db, match_out)
    return match_out

