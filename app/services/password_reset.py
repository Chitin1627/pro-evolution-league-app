from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from threading import RLock
import time
from typing import Deque, Dict, Optional
from sqlalchemy.orm import Session

from app.config import settings
from app.models import PasswordResetToken, User
from app.seed import hash_password

_rate_lock = RLock()
_rate_buckets: Dict[str, Deque[float]] = defaultdict(deque)


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize naive SQLite datetimes to UTC so comparisons match PostgreSQL TIMESTAMPTZ."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_reset_token(raw_token: str) -> str:
    """Compute a deterministic SHA-256 hex digest of a raw password reset token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def check_rate_limit(key: str, max_requests: int, window_seconds: int) -> bool:
    """
    Sliding-window in-memory rate limiter.
    Returns True if the request is allowed, False if the rate limit is exceeded.
    """
    now = time.monotonic()
    cutoff = now - window_seconds
    with _rate_lock:
        bucket = _rate_buckets[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= max_requests:
            return False
        bucket.append(now)
        return True


def clear_rate_limits() -> None:
    """Reset in-memory rate limit buckets (intended for unit/integration tests)."""
    with _rate_lock:
        _rate_buckets.clear()


def create_password_reset_token(db: Session, user: User) -> tuple[str, PasswordResetToken]:
    """
    Generate a cryptographically secure, single-use, time-limited reset token.
    Only the SHA-256 hash is persisted in the database; the raw token is returned once.
    """
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_reset_token(raw_token)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)

    record = PasswordResetToken(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=expires_at,
        created_at=now,
        used_at=None,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return raw_token, record


def get_valid_reset_token(db: Session, raw_token: str) -> Optional[PasswordResetToken]:
    """
    Look up a password reset token by its SHA-256 hash and verify it is unused and unexpired.
    """
    if not raw_token or len(raw_token) < 16:
        return None
    token_hash = hash_reset_token(raw_token.strip())
    record = (
        db.query(PasswordResetToken)
        .filter(PasswordResetToken.token_hash == token_hash)
        .first()
    )
    if not record:
        return None
    if record.used_at is not None:
        return None
    now = datetime.now(timezone.utc)
    if _ensure_utc(record.expires_at) <= now:
        return None
    return record


def consume_reset_token_and_update_password(
    db: Session, raw_token: str, new_password: str
) -> bool:
    """
    Validate the reset token, update the user's password hash, and invalidate
    this token (plus any other outstanding unused tokens for the same user).
    Returns True if updated, False if the token is invalid, expired, or already used.
    """
    record = get_valid_reset_token(db, raw_token)
    if not record:
        return False

    user = db.query(User).filter(User.id == record.user_id).first()
    if not user:
        return False

    now = datetime.now(timezone.utc)
    user.hashed_password = hash_password(new_password)

    # Mark this token and any other unused tokens for this user as consumed
    (
        db.query(PasswordResetToken)
        .filter(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
        )
        .update({"used_at": now}, synchronize_session=False)
    )
    db.commit()
    return True
