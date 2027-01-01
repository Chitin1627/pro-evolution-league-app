from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import List, Optional
from sqlalchemy.orm import Session

from app.auth import get_active_season, get_system_settings_model, update_system_setting
from app.cache import clear_all_cache, is_deadline_passed, set_next_deadline
from app.models import Match, MatchStat, MatchStatus, Team

IST = timezone(timedelta(hours=5, minutes=30))
BUFFER_DAYS = 3
_deadline_lock = RLock()


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_ist_time(time_str: str) -> tuple[int, int, int]:
    """Parse an HH:MM or HH:MM:SS string into (hour, minute, second)."""
    parts = [int(p) for p in time_str.strip().split(":")]
    if len(parts) == 2:
        return parts[0], parts[1], 0
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise ValueError(f"Invalid IST time format: {time_str}")


def compute_next_thursday_midnight(
    reference_dt: Optional[datetime] = None,
    cutoff_day: int = 3,
    cutoff_time_ist: str = "23:59:59",
) -> datetime:
    """
    Calculate the upcoming week-end cutoff deadline in IST (returned in UTC)
    for Matchweek 1. Defaults to Thursday (3) 23:59:59 IST.
    """
    hour, minute, second = parse_ist_time(cutoff_time_ist)
    now = reference_dt or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(IST)

    # weekday(): Monday=0 ... Thursday=3, Friday=4, Saturday=5, Sunday=6
    days_until = (cutoff_day - now_ist.weekday()) % 7
    if days_until == 0:
        # If generated on the cutoff day, Matchweek 1 runs until next week's cutoff
        days_until = 7

    first_cutoff_ist = (now_ist + timedelta(days=days_until)).replace(
        hour=hour, minute=minute, second=second, microsecond=0
    )
    return first_cutoff_ist.astimezone(timezone.utc)


def is_within_match_edit_window(
    match: Match,
    now: Optional[datetime] = None,
    buffer_days: int = BUFFER_DAYS,
) -> bool:
    """Return True if `now` is on or before `match.deadline + buffer_days` (or no deadline is set)."""
    if match.deadline is None:
        return True
    current = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
    return current <= _ensure_utc(match.deadline) + timedelta(days=buffer_days)


def generate_round_robin_fixtures(
    db: Session,
    multiplier: int = 2,
    matches_per_week: int = 1,
    start_friday_deadline: Optional[datetime] = None,
    season_id: Optional[int] = None,
) -> List[Match]:
    """
    Generate the active (or specified) season's fixtures using the Circle Method (Berger tables).
    - multiplier = 1: single round-robin (every team plays every other team once)
    - multiplier = 2: double round-robin (home & away)
    - multiplier = k: k passes, flipping home/away on each subsequent cycle.
    - matches_per_week = m: groups m Berger rounds into each matchweek so every
      team plays m matches per week (with the same deadline).
    Only modifies matches/stats belonging to `season_id`; archived seasons are preserved.
    """
    if matches_per_week < 1:
        raise ValueError("matches_per_week must be at least 1.")

    sid = season_id if season_id is not None else get_active_season(db).id

    teams = db.query(Team).filter(Team.season_id == sid).order_by(Team.id.asc()).all()
    if len(teams) < 2:
        raise ValueError("At least 2 teams are required to generate tournament fixtures.")

    # Clear ONLY this season's existing matches and match stats
    db.query(MatchStat).filter(MatchStat.season_id == sid).delete()
    db.query(Match).filter(Match.season_id == sid).delete()
    db.flush()

    team_ids: List[Optional[int]] = [t.id for t in teams]
    if len(team_ids) % 2 != 0:
        team_ids.append(None)  # Dummy BYE slot if an odd number of teams exists

    n = len(team_ids)
    rounds_per_cycle = n - 1
    half = n // 2

    base_cycle_rounds: List[List[tuple[int, int]]] = []
    rotation = list(team_ids)

    for round_idx in range(rounds_per_cycle):
        round_pairings: List[tuple[int, int]] = []
        for i in range(half):
            t1 = rotation[i]
            t2 = rotation[n - 1 - i]
            if t1 is not None and t2 is not None:
                # Alternate home/away for the fixed pivot team and even/odd indices
                if (i == 0 and round_idx % 2 == 1) or (i > 0 and (i + round_idx) % 2 == 1):
                    round_pairings.append((t2, t1))
                else:
                    round_pairings.append((t1, t2))
        base_cycle_rounds.append(round_pairings)

        # Rotate all elements except the first fixed pivot element
        rotation = [rotation[0]] + [rotation[-1]] + rotation[1:-1]

    sys_settings = get_system_settings_model(db)
    mw1_deadline = start_friday_deadline or compute_next_thursday_midnight(
        cutoff_day=sys_settings.week_end_day,
        cutoff_time_ist=sys_settings.week_end_time_ist,
    )
    created_matches: List[Match] = []
    global_round_idx = 0

    for cycle in range(multiplier):
        flip_home_away = cycle % 2 == 1
        for round_pairings in base_cycle_rounds:
            current_mw = (global_round_idx // matches_per_week) + 1
            mw_deadline = mw1_deadline + timedelta(days=7 * (current_mw - 1))
            for home_id, away_id in round_pairings:
                actual_home = away_id if flip_home_away else home_id
                actual_away = home_id if flip_home_away else away_id
                match = Match(
                    season_id=sid,
                    matchweek=current_mw,
                    home_team_id=actual_home,
                    away_team_id=actual_away,
                    home_score=None,
                    away_score=None,
                    status=MatchStatus.PENDING,
                    deadline=mw_deadline,
                )
                db.add(match)
                created_matches.append(match)
            global_round_idx += 1

    db.commit()
    for m in created_matches:
        db.refresh(m)

    return created_matches


def reschedule_remaining_fixtures(
    db: Session,
    matches_per_week: int,
    current_matchweek: int = 1,
) -> dict:
    """
    Repack all remaining unplayed future matchweeks so that each team plays
    `matches_per_week` matches per week for the rest of the tournament.
    - Past matchweeks (< current_matchweek) are never modified.
    - Any matchweek >= current_matchweek that already has a non-PENDING match
      (SUBMITTED, ACCEPTED, DISPUTED, AUTO_DRAWN) is preserved intact; rescheduling
      begins from the next matchweek after the latest active/completed matchweek.
    """
    if matches_per_week < 1:
        raise ValueError("matches_per_week must be at least 1.")

    sid = get_active_season(db).id
    all_matches = (
        db.query(Match)
        .filter(Match.season_id == sid)
        .order_by(Match.matchweek.asc(), Match.id.asc())
        .all()
    )
    if not all_matches:
        return {
            "rescheduled_matches": 0,
            "start_matchweek": current_matchweek,
            "total_matchweeks": 0,
        }

    non_pending_at_or_after = [
        m for m in all_matches
        if m.matchweek >= current_matchweek and m.status != MatchStatus.PENDING
    ]
    if non_pending_at_or_after:
        start_mw = max(m.matchweek for m in non_pending_at_or_after) + 1
    else:
        start_mw = current_matchweek

    remaining_matches = [m for m in all_matches if m.matchweek >= start_mw]
    if not remaining_matches:
        return {
            "rescheduled_matches": 0,
            "start_matchweek": start_mw,
            "total_matchweeks": max(m.matchweek for m in all_matches),
        }

    # Determine the Friday deadline anchor for `start_mw`
    anchor_deadline: Optional[datetime] = None
    for m in remaining_matches:
        if m.matchweek == start_mw and m.deadline is not None:
            anchor_deadline = m.deadline
            break

    if anchor_deadline is None:
        earlier_with_deadline = [
            m for m in all_matches
            if m.matchweek < start_mw and m.deadline is not None
        ]
        if earlier_with_deadline:
            last_prev = max(earlier_with_deadline, key=lambda m: m.matchweek)
            anchor_deadline = last_prev.deadline + timedelta(
                days=7 * (start_mw - last_prev.matchweek)
            )
        else:
            sys_settings = get_system_settings_model(db)
            anchor_deadline = compute_next_thursday_midnight(
                cutoff_day=sys_settings.week_end_day,
                cutoff_time_ist=sys_settings.week_end_time_ist,
            )

    # Reconstruct individual Berger rounds (each team plays at most once per round)
    rounds: List[List[Match]] = []
    round_teams: List[set[int]] = []

    for m in remaining_matches:
        placed = False
        for idx, used in enumerate(round_teams):
            if m.home_team_id not in used and m.away_team_id not in used:
                rounds[idx].append(m)
                used.add(m.home_team_id)
                used.add(m.away_team_id)
                placed = True
                break
        if not placed:
            rounds.append([m])
            round_teams.append({m.home_team_id, m.away_team_id})

    # Reassign matchweeks & deadlines according to the new matches_per_week
    for r_idx, r_matches in enumerate(rounds):
        week_offset = r_idx // matches_per_week
        new_mw = start_mw + week_offset
        new_deadline = anchor_deadline + timedelta(days=7 * week_offset)
        for m in r_matches:
            m.matchweek = new_mw
            m.deadline = new_deadline

    db.commit()
    total_mws = max(m.matchweek for m in all_matches)
    return {
        "rescheduled_matches": len(remaining_matches),
        "start_matchweek": start_mw,
        "total_matchweeks": total_mws,
    }


def apply_cutoff_to_upcoming_matchweeks(
    db: Session,
    cutoff_day: int,
    cutoff_time_ist: str,
    current_matchweek: int,
) -> int:
    """
    Update deadlines (stored in UTC) for all matches in `current_matchweek` and
    future matchweeks (>= current_matchweek) to the specified IST weekday and time.
    Past matchweeks (< current_matchweek) are untouched.
    """
    sid = get_active_season(db).id
    hour, minute, second = parse_ist_time(cutoff_time_ist)
    matches = (
        db.query(Match)
        .filter(Match.season_id == sid, Match.matchweek >= current_matchweek)
        .order_by(Match.matchweek.asc(), Match.id.asc())
        .all()
    )
    if not matches:
        return 0

    fallback_anchor = compute_next_thursday_midnight(
        cutoff_day=cutoff_day,
        cutoff_time_ist=cutoff_time_ist,
    )
    updated_count = 0

    for m in matches:
        if m.deadline is not None:
            dl_ist = _ensure_utc(m.deadline).astimezone(IST)
            week_monday = dl_ist.replace(hour=hour, minute=minute, second=second, microsecond=0) - timedelta(
                days=dl_ist.weekday()
            )
            new_deadline_utc = (week_monday + timedelta(days=cutoff_day)).astimezone(timezone.utc)
        else:
            new_deadline_utc = fallback_anchor + timedelta(days=7 * (m.matchweek - current_matchweek))

        m.deadline = new_deadline_utc
        updated_count += 1

    db.commit()
    return updated_count


def _advance_matchweek_if_expired(db: Session, now: datetime) -> bool:
    """
    Advance `current_matchweek` in SystemSettings when `season_live` is enabled
    and all matches in the current matchweek have passed their deadline.
    Returns True if `current_matchweek` was updated.
    """
    sys_settings = get_system_settings_model(db)
    if not sys_settings.season_live:
        return False

    sid = sys_settings.current_season_id
    current_mw = sys_settings.current_matchweek
    advanced = False

    while True:
        mw_matches = (
            db.query(Match)
            .filter(Match.season_id == sid, Match.matchweek == current_mw)
            .all()
        )
        if not mw_matches:
            break
        all_expired = all(
            m.deadline is not None and now > _ensure_utc(m.deadline)
            for m in mw_matches
        )
        if not all_expired:
            break

        has_next_mw = (
            db.query(Match.id)
            .filter(Match.season_id == sid, Match.matchweek == current_mw + 1)
            .first()
            is not None
        )
        if not has_next_mw:
            break

        current_mw += 1
        advanced = True

    if advanced:
        update_system_setting(db, "current_matchweek", str(current_mw))
    return advanced


def enforce_expired_match_deadlines(
    db: Session,
    up_to_matchweek: Optional[int] = None,
    force_all_pending_in_matchweek: bool = False,
) -> int:
    """
    Assign a 0-0 draw (status = AUTO_DRAWN) to unplayed (PENDING) matches:
    - Automatically when their Thursday 23:59:59 IST deadline has passed, OR
    - Immediately for a specified matchweek when triggered by the Admin.
    Also advances `current_matchweek` when the active matchweek's deadline passes.
    Returns the number of matches converted to AUTO_DRAWN.
    """
    # Clear in-memory settings/match caches first so if the 24/7 bot already
    # enforced this cutoff via NeonDB fallback, Render reads fresh DB state.
    clear_all_cache()
    sid = get_active_season(db).id
    now = datetime.now(timezone.utc)
    query = db.query(Match).filter(
        Match.season_id == sid, Match.status == MatchStatus.PENDING
    )

    if up_to_matchweek is not None:
        query = query.filter(Match.matchweek <= up_to_matchweek)

    pending_matches = query.all()
    auto_drawn_count = 0
    affected_matchweeks: set[int] = set()

    for match in pending_matches:
        deadline = _ensure_utc(match.deadline) if match.deadline is not None else None

        is_expired = (
            deadline is not None and now > deadline + timedelta(days=BUFFER_DAYS)
        )
        if force_all_pending_in_matchweek or is_expired:
            match.home_score = 0
            match.away_score = 0
            match.status = MatchStatus.AUTO_DRAWN
            match.verified_at = now
            auto_drawn_count += 1
            affected_matchweeks.add(match.matchweek)

    prev_mw = get_system_settings_model(db).current_matchweek if not force_all_pending_in_matchweek else None
    advanced = (
        _advance_matchweek_if_expired(db, now)
        if not force_all_pending_in_matchweek
        else False
    )

    if auto_drawn_count > 0 or advanced:
        db.commit()
        clear_all_cache()

    refresh_next_deadline(db)

    if auto_drawn_count > 0 or advanced:
        from app.services.bot_webhook import (
            emit_matchweek_complete_if_done,
            emit_matchweek_started,
            emit_schedule_updated,
        )

        new_mw = get_system_settings_model(db).current_matchweek
        recap_mws = set(affected_matchweeks)
        if advanced and prev_mw is not None:
            recap_mws.update(range(prev_mw, new_mw))

        for mw in sorted(affected_matchweeks):
            emit_schedule_updated(db, mw)
        for mw in sorted(recap_mws):
            emit_matchweek_complete_if_done(db, mw)
        if advanced:
            emit_matchweek_started(db, new_mw)

    return auto_drawn_count


def refresh_next_deadline(db: Session) -> Optional[datetime]:
    """
    Compute and store the earliest UTC timestamp capable of triggering either:
    1. A PENDING match auto-draw, OR
    2. Advancing `current_matchweek` (only when `season_live` is True and `current_matchweek + 1` exists).
    """
    sid = get_active_season(db).id
    candidates: List[datetime] = [
        _ensure_utc(d) + timedelta(days=BUFFER_DAYS)
        for (d,) in db.query(Match.deadline)
        .filter(
            Match.season_id == sid,
            Match.status == MatchStatus.PENDING,
            Match.deadline.isnot(None),
        )
        .all()
    ]

    sys_settings = get_system_settings_model(db)
    if sys_settings.season_live:
        current_mw = sys_settings.current_matchweek
        has_next_mw = (
            db.query(Match.id)
            .filter(Match.season_id == sid, Match.matchweek == current_mw + 1)
            .first()
            is not None
        )
        if has_next_mw:
            mw_deadlines = [
                d
                for (d,) in db.query(Match.deadline)
                .filter(Match.season_id == sid, Match.matchweek == current_mw)
                .all()
            ]
            if mw_deadlines and all(d is not None for d in mw_deadlines):
                candidates.append(max(_ensure_utc(d) for d in mw_deadlines))

    next_dl = min(candidates) if candidates else None
    set_next_deadline(next_dl)
    return next_dl


def enforce_expired_match_deadlines_if_needed(db: Session) -> int:
    """
    Fast-path wrapper that checks `is_deadline_passed()` in memory (0 DB queries)
    and only runs `enforce_expired_match_deadlines(db)` when a cutoff has passed.
    """
    if not is_deadline_passed():
        return 0
    with _deadline_lock:
        if not is_deadline_passed():
            return 0
        return enforce_expired_match_deadlines(db)

