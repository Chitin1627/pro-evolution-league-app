from datetime import datetime, timezone
from typing import List, Optional, Set
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.auth import (
    get_active_season,
    get_admin_user,
    get_system_settings_model,
    get_user_team,
    resolve_season_id,
    serialize_user,
    update_system_setting,
    user_has_past_season_history,
)
from app.cache import clear_all_cache, invalidate, invalidate_prefix
from app.config import settings
from app.database import get_db
from app.models import Match, MatchStat, MatchStatus, Preference, Season, SeasonPlayer, Team, User
from app.routers.auth import resolve_base_url
from app.routers.teams import serialize_team
from app.serializers import serialize_match
from app.services.bot_webhook import (
    emit_match_accepted,
    emit_match_disputed,
    emit_matchweek_complete_if_done,
    emit_matchweek_started,
    emit_schedule_updated,
    emit_season_reset,
)
from app.schemas import (
    AdminMatchOverrideIn,
    GenerateFixturesIn,
    MatchOut,
    SeasonEnrollmentUpdateIn,
    SeasonOut,
    StartNewSeasonIn,
    SystemSettingsOut,
    SystemSettingsUpdateIn,
    UserOut,
)
from app.services.matchmaking import run_partner_matchmaking
from app.services.password_reset import create_password_reset_token
from app.services.scheduler import (
    apply_cutoff_to_upcoming_matchweeks,
    enforce_expired_match_deadlines,
    generate_round_robin_fixtures,
    refresh_next_deadline,
    reschedule_remaining_fixtures,
)

router = APIRouter(prefix="/api/admin", tags=["Admin Controls"])


@router.get("/settings", response_model=SystemSettingsOut)
def admin_get_settings(
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Retrieve all system settings for the Admin Dashboard."""
    return get_system_settings_model(db)


@router.put("/settings", response_model=SystemSettingsOut)
def admin_update_settings(
    payload: SystemSettingsUpdateIn,
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Update system phase toggles, stat tracking switches, and matchweek settings."""
    prev_settings = get_system_settings_model(db)
    updates = payload.model_dump(exclude_none=True)
    for key, val in updates.items():
        if isinstance(val, bool):
            update_system_setting(db, key, "true" if val else "false")
        else:
            update_system_setting(db, key, str(val))
    db.commit()
    clear_all_cache()

    updated_settings = get_system_settings_model(db)
    if "matches_per_week" in updates:
        reschedule_remaining_fixtures(
            db,
            matches_per_week=updated_settings.matches_per_week,
            current_matchweek=updated_settings.current_matchweek,
        )
    if "week_end_day" in updates or "week_end_time_ist" in updates:
        apply_cutoff_to_upcoming_matchweeks(
            db,
            cutoff_day=updated_settings.week_end_day,
            cutoff_time_ist=updated_settings.week_end_time_ist,
            current_matchweek=updated_settings.current_matchweek,
        )

    clear_all_cache()
    enforce_expired_match_deadlines(db)
    final_settings = get_system_settings_model(db)

    if final_settings.season_live:
        if final_settings.current_matchweek != prev_settings.current_matchweek:
            emit_matchweek_started(db, final_settings.current_matchweek)
        elif any(
            k in updates
            for k in ("matches_per_week", "week_end_day", "week_end_time_ist")
        ):
            emit_schedule_updated(db, final_settings.current_matchweek)

    return final_settings


@router.post("/seasons/start", status_code=status.HTTP_201_CREATED)
def admin_start_new_season(
    payload: StartNewSeasonIn,
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Archive the current season (preserving all teams, fixtures, preferences,
    standings, and player stats) and start a brand-new season in Pre-Season
    (Registration Open, Matchweek 1). Existing non-admin players are automatically
    enrolled unless opted out.
    """
    now = datetime.now(timezone.utc)
    current_season = get_active_season(db)
    current_season.is_active = False
    if current_season.ended_at is None:
        current_season.ended_at = now

    max_num = (
        db.query(Season.season_number)
        .order_by(Season.season_number.desc())
        .first()
    )
    next_num = (int(max_num[0]) if max_num else current_season.season_number) + 1
    season_name = payload.name or f"Season {next_num}"

    new_season = Season(
        season_number=next_num,
        name=season_name,
        is_active=True,
        started_at=now,
    )
    db.add(new_season)
    db.flush()

    enrolled_count = 0
    if payload.auto_enroll_existing_players:
        existing_players = (
            db.query(User)
            .filter(User.is_admin == False)  # noqa: E712
            .order_by(User.id.asc())
            .all()
        )
        for p in existing_players:
            db.add(SeasonPlayer(season_id=new_season.id, user_id=p.id))
            enrolled_count += 1

    update_system_setting(db, "current_season_id", str(new_season.id))
    update_system_setting(db, "registration_open", "true")
    update_system_setting(db, "preferences_open", "false")
    update_system_setting(db, "team_setup_open", "false")
    update_system_setting(db, "season_live", "false")
    update_system_setting(db, "current_matchweek", "1")
    db.commit()
    db.refresh(new_season)

    clear_all_cache()
    refresh_next_deadline(db)
    emit_season_reset()

    season_out = SeasonOut(
        id=new_season.id,
        season_number=new_season.season_number,
        name=new_season.name,
        is_active=new_season.is_active,
        started_at=new_season.started_at,
        ended_at=new_season.ended_at,
        team_count=0,
        match_count=0,
    )
    return {
        "detail": (
            f"Archived '{current_season.name}' and started '{new_season.name}' "
            f"with {enrolled_count} enrolled player(s). Registration is now open."
        ),
        "season": season_out,
        "enrolled_players_count": enrolled_count,
        "settings": get_system_settings_model(db),
    }


@router.put("/seasons/current/players/{user_id}", response_model=UserOut)
def admin_update_season_enrollment(
    user_id: int,
    payload: SeasonEnrollmentUpdateIn,
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Include or exclude a non-admin player for the currently active season without
    deleting their account or affecting any past season records.
    """
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )
    if target.is_admin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Administrator accounts do not participate as players.",
        )

    active_season = get_active_season(db)
    existing = (
        db.query(SeasonPlayer)
        .filter(
            SeasonPlayer.season_id == active_season.id,
            SeasonPlayer.user_id == target.id,
        )
        .first()
    )

    if payload.enrolled:
        if not existing:
            db.add(SeasonPlayer(season_id=active_season.id, user_id=target.id))
            db.commit()
    else:
        existing_team = get_user_team(db, target.id, season_id=active_season.id)
        if existing_team:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Cannot exclude '{target.name}' because they are already paired on "
                    f"'{existing_team.name}' in {active_season.name}."
                ),
            )
        if existing:
            db.delete(existing)
        # Clean up active-season preferences involving this player so remaining players' lists stay consistent
        db.query(Preference).filter(
            Preference.season_id == active_season.id,
            or_(
                Preference.user_id == target.id,
                Preference.ranked_user_id == target.id,
            ),
        ).delete(synchronize_session=False)
        db.commit()

    invalidate_prefix("leaderboard:")
    return serialize_user(db, target, season_id=active_season.id)


@router.get("/users", response_model=List[UserOut])
def admin_list_users(
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """List all registered users with their active-season team & enrollment status."""
    active_season = get_active_season(db)
    sid = active_season.id
    users = db.query(User).order_by(User.is_admin.desc(), User.id.asc()).all()

    enrolled_ids: Set[int] = {
        uid
        for (uid,) in db.query(SeasonPlayer.user_id)
        .filter(SeasonPlayer.season_id == sid)
        .all()
    }

    history_ids: Set[int] = set()
    for p1, p2 in (
        db.query(Team.player1_id, Team.player2_id).filter(Team.season_id != sid).all()
    ):
        history_ids.add(p1)
        history_ids.add(p2)
    for (uid,) in (
        db.query(MatchStat.user_id).filter(MatchStat.season_id != sid).distinct().all()
    ):
        history_ids.add(uid)

    return [
        serialize_user(
            db,
            u,
            season_id=sid,
            enrolled_user_ids=enrolled_ids,
            history_user_ids=history_ids,
        )
        for u in users
    ]


@router.delete("/users/{user_id}", status_code=status.HTTP_200_OK)
def admin_delete_user(
    user_id: int,
    admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Allow Admin to delete duplicate or erroneous user accounts without past season history."""
    if user_id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot delete your own active Admin account.",
        )

    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    active_season = get_active_season(db)
    if user_has_past_season_history(db, target.id, active_season_id=active_season.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Cannot permanently delete '{target.name}' because they have historical records "
                "in a past season. Exclude them from the current season instead."
            ),
        )

    db.delete(target)
    db.commit()
    clear_all_cache()
    refresh_next_deadline(db)
    return {"detail": f"Deleted user '{target.name}' (@{target.efootball_username})."}


@router.post("/users/{user_id}/recovery-link")
def admin_generate_recovery_link(
    user_id: int,
    request: Request,
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Generate a single-use, time-limited password reset link for an existing user
    (e.g. a player who forgot their password and cannot log in).
    The Commissioner never sets or views the user's password.
    """
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    raw_token, _ = create_password_reset_token(db, target)
    recovery_url = f"{resolve_base_url(request)}/reset-password?token={raw_token}"
    return {
        "detail": (
            f"Generated single-use recovery link for @{target.efootball_username} "
            f"(valid for {settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES} minutes)."
        ),
        "recovery_url": recovery_url,
        "expires_in_minutes": settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES,
    }


@router.post("/matchmaking/run")
def admin_trigger_matchmaking(
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Execute the Stable Roommate / Minimum-Weight Matching algorithm to pair all
    non-admin players into 2v2 teams based on mutual preference rankings.
    Automatically closes registration & preferences and opens the Team Setup phase.
    """
    try:
        teams, algorithm_used = run_partner_matchmaking(db)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    update_system_setting(db, "registration_open", "false")
    update_system_setting(db, "preferences_open", "false")
    update_system_setting(db, "team_setup_open", "true")
    db.commit()
    clear_all_cache()
    refresh_next_deadline(db)

    return {
        "detail": f"Successfully paired {len(teams) * 2} players into {len(teams)} teams using {algorithm_used}.",
        "algorithm": algorithm_used,
        "teams": [serialize_team(t) for t in teams],
        "settings": get_system_settings_model(db),
    }


@router.post("/fixtures/generate")
def admin_generate_season_fixtures(
    payload: GenerateFixturesIn,
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Generate the entire season's round-robin fixtures using the configured multiplier
    (1 = single round-robin, 2 = home & away double round-robin, etc.).
    Automatically activates the Live Season at Matchweek 1.
    """
    sys_settings = get_system_settings_model(db)
    multiplier = (
        payload.round_robin_multiplier
        if payload.round_robin_multiplier is not None
        else sys_settings.round_robin_multiplier
    )
    matches_per_week = (
        payload.matches_per_week
        if payload.matches_per_week is not None
        else sys_settings.matches_per_week
    )

    start_friday: Optional[datetime] = None
    if payload.start_friday_iso:
        try:
            start_friday = datetime.fromisoformat(
                payload.start_friday_iso.replace("Z", "+00:00")
            )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid ISO datetime format for start_friday_iso.",
            )

    try:
        matches = generate_round_robin_fixtures(
            db,
            multiplier=multiplier,
            matches_per_week=matches_per_week,
            start_friday_deadline=start_friday,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    update_system_setting(db, "round_robin_multiplier", str(multiplier))
    update_system_setting(db, "matches_per_week", str(matches_per_week))
    update_system_setting(db, "current_matchweek", "1")
    update_system_setting(db, "season_live", "true")
    db.commit()
    clear_all_cache()
    refresh_next_deadline(db)
    emit_season_reset()
    emit_matchweek_started(db, 1)

    max_mw = max((m.matchweek for m in matches), default=1)
    return {
        "detail": (
            f"Generated {len(matches)} fixtures across {max_mw} matchweeks "
            f"(Multiplier: {multiplier}x, {matches_per_week} match(es)/team/week)."
        ),
        "total_matches": len(matches),
        "total_matchweeks": max_mw,
        "matches_per_week": matches_per_week,
        "settings": get_system_settings_model(db),
    }


@router.post("/matches/auto-draw")
def admin_process_auto_draws(
    matchweek: Optional[int] = Query(default=None),
    force_matchweek: bool = Query(default=False),
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Enforce Thursday 23:59:59 IST deadlines (assigning 0-0 AUTO_DRAWN to unplayed matches).
    If `force_matchweek=true` and `matchweek` is provided, immediately assigns 0-0
    draws to all remaining unplayed matches in that matchweek.
    """
    count = enforce_expired_match_deadlines(
        db,
        up_to_matchweek=matchweek,
        force_all_pending_in_matchweek=force_matchweek,
    )
    return {
        "detail": f"Assigned 0-0 auto-draw to {count} unplayed match(es).",
        "auto_drawn_count": count,
    }


@router.get("/disputes", response_model=List[MatchOut])
def admin_list_disputed_matches(
    season_id: Optional[int] = Query(default=None),
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Return all matches currently flagged as DISPUTED for the active (or specified) season."""
    sid = resolve_season_id(db, season_id)
    matches = (
        db.query(Match)
        .filter(Match.season_id == sid, Match.status == MatchStatus.DISPUTED)
        .order_by(Match.matchweek.asc(), Match.id.asc())
        .all()
    )
    return [serialize_match(db, m) for m in matches]


@router.put("/matches/{match_id}/override", response_model=MatchOut)
def admin_override_match(
    match_id: int,
    payload: AdminMatchOverrideIn,
    _admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """
    Retroactively edit any match score, status, or individual player statistics
    at any time, even after the matchweek has concluded.
    """
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found.",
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

    was_final = match.status in (MatchStatus.ACCEPTED, MatchStatus.AUTO_DRAWN)
    now = datetime.now(timezone.utc)
    match.home_score = payload.home_score
    match.away_score = payload.away_score
    match.status = payload.status
    match.verified_at = now
    if match.submitted_at is None:
        match.submitted_at = now

    # Replace match stats if provided or ensure all 4 players have stat rows
    db.query(MatchStat).filter(MatchStat.match_id == match.id).delete()
    db.flush()

    stat_map = {st.user_id: st for st in payload.player_stats}
    for pid in sorted(valid_player_ids):
        st_in = stat_map.get(pid)
        db.add(
            MatchStat(
                season_id=match.season_id,
                match_id=match.id,
                user_id=pid,
                total_points=st_in.total_points if st_in else 0,
                goals=st_in.goals if st_in else 0,
                assists=st_in.assists if st_in else 0,
            )
        )

    db.commit()
    db.refresh(match)
    invalidate_prefix("standings:", "leaderboard:", "matches:", "my_current:")
    refresh_next_deadline(db)
    match_out = serialize_match(db, match)
    active_season = get_active_season(db)
    if match.season_id == active_season.id:
        if payload.status in (MatchStatus.ACCEPTED, MatchStatus.AUTO_DRAWN):
            emit_match_accepted(db, match_out, is_update=was_final)
            emit_matchweek_complete_if_done(db, match.matchweek)
        elif payload.status == MatchStatus.DISPUTED:
            emit_match_disputed(db, match_out)
    return match_out

