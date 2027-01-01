from datetime import datetime, timedelta, timezone
import hmac
from typing import Dict, Optional, Set
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.cache import get_cached, invalidate, set_cached
from app.config import settings
from app.database import get_db
from app.models import MatchStat, Season, SeasonPlayer, SystemSetting, Team, User
from app.schemas import SystemSettingsOut, UserOut

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
oauth2_scheme_optional = OAuth2PasswordBearer(
    tokenUrl="/api/auth/login", auto_error=False
)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed JWT access token."""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta
        if expires_delta
        else timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(
        to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM
    )


def get_active_season(db: Session) -> Season:
    """Return the currently active Season (creating Season 1 if none exist)."""
    season = (
        db.query(Season)
        .filter(Season.is_active == True)  # noqa: E712
        .order_by(Season.season_number.desc())
        .first()
    )
    if season:
        return season

    latest = db.query(Season).order_by(Season.season_number.desc()).first()
    if latest:
        latest.is_active = True
        db.commit()
        db.refresh(latest)
        return latest

    season = Season(
        season_number=1,
        name="Season 1",
        is_active=True,
        started_at=datetime.now(timezone.utc),
    )
    db.add(season)
    db.commit()
    db.refresh(season)
    return season


def resolve_season_id(db: Session, season_id: Optional[int] = None) -> int:
    """Return the requested season_id (validated) or default to the active season's ID."""
    if season_id is None:
        return get_active_season(db).id
    exists = db.query(Season.id).filter(Season.id == season_id).first()
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Season #{season_id} not found.",
        )
    return season_id


def get_user_team(
    db: Session, user_id: int, season_id: Optional[int] = None
) -> Optional[Team]:
    """Find the 2v2 team that a user belongs to in the given (or active) season."""
    sid = season_id if season_id is not None else get_active_season(db).id
    return (
        db.query(Team)
        .filter(
            Team.season_id == sid,
            or_(Team.player1_id == user_id, Team.player2_id == user_id),
        )
        .first()
    )


def user_has_past_season_history(
    db: Session, user_id: int, active_season_id: Optional[int] = None
) -> bool:
    """Return True if a user appears in any archived/past season's teams or match stats."""
    sid = active_season_id if active_season_id is not None else get_active_season(db).id
    has_team = (
        db.query(Team.id)
        .filter(
            Team.season_id != sid,
            or_(Team.player1_id == user_id, Team.player2_id == user_id),
        )
        .first()
        is not None
    )
    if has_team:
        return True
    return (
        db.query(MatchStat.id)
        .filter(MatchStat.season_id != sid, MatchStat.user_id == user_id)
        .first()
        is not None
    )


def serialize_user(
    db: Session,
    user: User,
    season_id: Optional[int] = None,
    enrolled_user_ids: Optional[Set[int]] = None,
    history_user_ids: Optional[Set[int]] = None,
) -> UserOut:
    """Serialize a User ORM instance including their active-season team & enrollment status."""
    sid = season_id if season_id is not None else get_active_season(db).id
    team = get_user_team(db, user.id, season_id=sid)

    if user.is_admin:
        enrolled = False
    elif enrolled_user_ids is not None:
        enrolled = user.id in enrolled_user_ids
    else:
        enrolled = (
            db.query(SeasonPlayer.id)
            .filter(SeasonPlayer.season_id == sid, SeasonPlayer.user_id == user.id)
            .first()
            is not None
        )

    if user.is_admin:
        has_history = False
    elif history_user_ids is not None:
        has_history = user.id in history_user_ids
    else:
        has_history = user_has_past_season_history(db, user.id, active_season_id=sid)

    return UserOut(
        id=user.id,
        name=user.name,
        efootball_username=user.efootball_username,
        is_admin=user.is_admin,
        created_at=user.created_at,
        team_id=team.id if team else None,
        team_name=team.name if team else None,
        enrolled_in_current_season=enrolled,
        has_past_season_history=has_history,
    )


def _decode_user_from_token(token: str, db: Session) -> User:
    """Validate a JWT Bearer token and load the corresponding User."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
        sub: Optional[str] = payload.get("sub")
        if sub is None:
            raise credentials_exception
        user_id = int(sub)
    except (JWTError, ValueError):
        raise credentials_exception

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise credentials_exception
    return user


def get_current_user(
    token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)
) -> User:
    """FastAPI dependency to validate the JWT Bearer token and load the active User."""
    return _decode_user_from_token(token, db)


def require_user_or_bot(
    token: Optional[str] = Depends(oauth2_scheme_optional),
    x_bot_secret: Optional[str] = Header(default=None, alias="X-Bot-Secret"),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Allow either an authenticated User JWT or a valid X-Bot-Secret service header."""
    if (
        x_bot_secret
        and settings.BOT_WEBHOOK_SECRET
        and hmac.compare_digest(x_bot_secret, settings.BOT_WEBHOOK_SECRET)
    ):
        return None
    if token:
        return _decode_user_from_token(token, db)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_admin_user(current_user: User = Depends(get_current_user)) -> User:
    """FastAPI dependency restricting access to Admin users."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required.",
        )
    return current_user


def get_system_settings_dict(db: Session) -> Dict[str, str]:
    """Return raw key-value dictionary of system settings."""
    rows = db.query(SystemSetting).all()
    return {row.key: row.value for row in rows}


def get_system_settings_model(db: Session) -> SystemSettingsOut:
    """Parse system_settings rows into a strongly-typed SystemSettingsOut schema."""
    hit, cached_val, ver = get_cached("system_settings")
    if hit:
        return cached_val

    raw = get_system_settings_dict(db)

    def as_bool(key: str, default: bool = False) -> bool:
        val = raw.get(key)
        if val is None:
            return default
        return val.lower() in ("true", "1", "yes")

    def as_int(key: str, default: int = 1) -> int:
        val = raw.get(key)
        try:
            return int(val) if val is not None else default
        except ValueError:
            return default

    active_season = get_active_season(db)

    result = SystemSettingsOut(
        registration_open=as_bool("registration_open", True),
        preferences_open=as_bool("preferences_open", False),
        team_setup_open=as_bool("team_setup_open", False),
        season_live=as_bool("season_live", False),
        round_robin_multiplier=as_int("round_robin_multiplier", 2),
        matches_per_week=as_int("matches_per_week", 1),
        current_matchweek=as_int("current_matchweek", 1),
        week_end_day=as_int("week_end_day", 3),
        week_end_time_ist=raw.get("week_end_time_ist", "23:59:59"),
        track_points=as_bool("track_points", True),
        track_goals=as_bool("track_goals", True),
        track_assists=as_bool("track_assists", True),
        current_season_id=active_season.id,
        current_season_number=active_season.season_number,
        current_season_name=active_season.name,
    )
    set_cached("system_settings", result, ver)
    return result


def update_system_setting(db: Session, key: str, value: str) -> None:
    """Upsert a single system setting key-value pair and invalidate cached settings."""
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row:
        row.value = str(value)
    else:
        db.add(SystemSetting(key=key, value=str(value)))
    invalidate("system_settings")

