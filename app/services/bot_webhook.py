from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.orm import Session, joinedload

from app.auth import get_active_season, get_system_settings_model
from app.database import SessionLocal
from app.models import Match, MatchStat, MatchStatus, Team
from app.schemas import MatchOut
from app.serializers import serialize_match
from app.services.interview_push import (
    dispatch_match_interview,
    is_interview_push_configured,
)
from app.services.telegram_push import (
    dispatch_event_to_telegram,
    is_telegram_push_configured,
)

# Single-worker in-process Python thread inside Render Web Service preserves strict FIFO order
# (e.g. season_reset -> matchweek_started, match_accepted -> matchweek_complete).
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-push")
# Dedicated worker for Gemini-powered interview generation so it never blocks scoreboard pushes.
_interview_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="interview-push")
_session_factory: Callable[[], Session] = SessionLocal


def set_webhook_session_factory(factory: Callable[[], Session]) -> None:
    """Allow overriding the background DB session factory in automated tests."""
    global _session_factory
    _session_factory = factory


def emit_bot_event(payload: Dict[str, Any]) -> Optional[Future]:
    """Queue an event for FIFO delivery straight to the Telegram Bot API if configured."""
    if not is_telegram_push_configured():
        return None
    return _executor.submit(dispatch_event_to_telegram, payload, _session_factory)


def serialize_week_matches(
    db: Session, matchweek: int, season_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Load and serialize all fixtures for a given matchweek in the active (or specified) season."""
    sid = season_id if season_id is not None else get_active_season(db).id
    teams = db.query(Team).filter(Team.season_id == sid).all()
    user_team_lookup: Dict[int, int] = {}
    for t in teams:
        user_team_lookup[t.player1_id] = t.id
        user_team_lookup[t.player2_id] = t.id

    matches = (
        db.query(Match)
        .options(
            joinedload(Match.home_team).joinedload(Team.player1),
            joinedload(Match.home_team).joinedload(Team.player2),
            joinedload(Match.away_team).joinedload(Team.player1),
            joinedload(Match.away_team).joinedload(Team.player2),
            joinedload(Match.player_stats).joinedload(MatchStat.user),
        )
        .filter(Match.season_id == sid, Match.matchweek == matchweek)
        .order_by(Match.id.asc())
        .all()
    )
    return [
        serialize_match(db, m, user_team_lookup).model_dump(mode="json")
        for m in matches
    ]


def is_matchweek_complete(
    db: Session, matchweek: int, season_id: Optional[int] = None
) -> bool:
    """Return True if the matchweek has fixtures and none remain pending/submitted/disputed."""
    sid = season_id if season_id is not None else get_active_season(db).id
    total = (
        db.query(Match.id)
        .filter(Match.season_id == sid, Match.matchweek == matchweek)
        .count()
    )
    if total == 0:
        return False
    unfinished = (
        db.query(Match.id)
        .filter(
            Match.season_id == sid,
            Match.matchweek == matchweek,
            Match.status.in_(
                (MatchStatus.PENDING, MatchStatus.SUBMITTED, MatchStatus.DISPUTED)
            ),
        )
        .count()
    )
    return unfinished == 0


def emit_season_reset() -> Optional[Future]:
    return emit_bot_event({"event": "season_reset"})


def emit_matchweek_started(db: Session, matchweek: int) -> Optional[Future]:
    if not is_telegram_push_configured():
        return None
    sys_out = get_system_settings_model(db).model_dump(mode="json")
    week_matches = serialize_week_matches(db, matchweek)
    return emit_bot_event(
        {
            "event": "matchweek_started",
            "matchweek": matchweek,
            "matches": week_matches,
            "settings": sys_out,
        }
    )


def emit_schedule_updated(db: Session, matchweek: int) -> Optional[Future]:
    if not is_telegram_push_configured():
        return None
    sys_out = get_system_settings_model(db).model_dump(mode="json")
    week_matches = serialize_week_matches(db, matchweek)
    return emit_bot_event(
        {
            "event": "schedule_updated",
            "matchweek": matchweek,
            "matches": week_matches,
            "settings": sys_out,
        }
    )


def emit_match_submitted(
    db: Session, match_out: MatchOut, is_update: bool = False
) -> Optional[Future]:
    if not is_telegram_push_configured():
        return None
    sys_out = get_system_settings_model(db).model_dump(mode="json")
    week_matches = serialize_week_matches(db, match_out.matchweek)
    return emit_bot_event(
        {
            "event": "match_submitted",
            "match": match_out.model_dump(mode="json"),
            "week_matches": week_matches,
            "settings": sys_out,
            "is_update": is_update,
        }
    )


def emit_match_interview(
    match_id: int,
    season_id: Optional[int] = None,
) -> Optional[Future]:
    """Queue post-match interview generation on a dedicated worker thread if configured."""
    if not is_interview_push_configured():
        return None
    return _interview_executor.submit(
        dispatch_match_interview,
        int(match_id),
        season_id,
        _session_factory,
    )


def emit_match_accepted(
    db: Session, match_out: MatchOut, is_update: bool = False
) -> Optional[Future]:
    if not is_update and match_out.status == MatchStatus.ACCEPTED:
        emit_match_interview(match_out.id, season_id=match_out.season_id)

    if not is_telegram_push_configured():
        return None
    sys_out = get_system_settings_model(db).model_dump(mode="json")
    week_matches = serialize_week_matches(db, match_out.matchweek)
    return emit_bot_event(
        {
            "event": "match_accepted",
            "match": match_out.model_dump(mode="json"),
            "week_matches": week_matches,
            "settings": sys_out,
            "is_update": is_update,
        }
    )


def emit_match_disputed(db: Session, match_out: MatchOut) -> Optional[Future]:
    if not is_telegram_push_configured():
        return None
    sys_out = get_system_settings_model(db).model_dump(mode="json")
    week_matches = serialize_week_matches(db, match_out.matchweek)
    return emit_bot_event(
        {
            "event": "match_disputed",
            "match": match_out.model_dump(mode="json"),
            "week_matches": week_matches,
            "settings": sys_out,
        }
    )


def emit_matchweek_complete_if_done(db: Session, matchweek: int) -> Optional[Future]:
    if not is_telegram_push_configured():
        return None
    if not is_matchweek_complete(db, matchweek):
        return None
    sys_out = get_system_settings_model(db).model_dump(mode="json")
    week_matches = serialize_week_matches(db, matchweek)
    return emit_bot_event(
        {
            "event": "matchweek_complete",
            "matchweek": matchweek,
            "matches": week_matches,
            "settings": sys_out,
        }
    )
