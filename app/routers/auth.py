import os
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.auth import (
    create_access_token,
    get_active_season,
    get_current_user,
    get_system_settings_model,
    serialize_user,
)
from app.cache import invalidate, invalidate_prefix
from app.config import settings
from app.database import get_db
from app.models import SeasonPlayer, User
from app.schemas import (
    ResetPasswordIn,
    TokenResponse,
    UserCreate,
    UserLogin,
    UserOut,
    UserProfileUpdateIn,
)
from app.seed import hash_password, verify_password
from app.services.password_reset import (
    check_rate_limit,
    consume_reset_token_and_update_password,
    get_valid_reset_token,
)

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


def _get_client_ip(request: Request) -> str:
    """Resolve the client's IP address respecting reverse-proxy headers (e.g. Render)."""
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def resolve_base_url(request: Request) -> str:
    """Determine the public base URL for admin-generated recovery links."""
    if settings.APP_BASE_URL:
        return settings.APP_BASE_URL
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if render_url:
        return render_url
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


@router.post(
    "/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED
)
def register_user(
    payload: UserCreate,
    db: Session = Depends(get_db),
):
    """
    Register a new player during the Registration Phase.
    Automatically returns a signed JWT session token.
    """
    sys_settings = get_system_settings_model(db)
    if not sys_settings.registration_open:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is currently closed by the League Administrator.",
        )

    username_clean = payload.efootball_username.strip()
    existing = (
        db.query(User)
        .filter(User.efootball_username == username_clean)
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An account with this eFootball username already exists.",
        )

    new_user = User(
        name=payload.name.strip(),
        efootball_username=username_clean,
        hashed_password=hash_password(payload.password),
        is_admin=False,
    )
    db.add(new_user)
    db.flush()

    active_season = get_active_season(db)
    db.add(SeasonPlayer(season_id=active_season.id, user_id=new_user.id))
    db.commit()
    db.refresh(new_user)
    invalidate_prefix("leaderboard:")

    token = create_access_token({"sub": str(new_user.id)})
    return TokenResponse(
        access_token=token,
        user=serialize_user(db, new_user),
    )


@router.post("/login", response_model=TokenResponse)
def login_user(payload: UserLogin, db: Session = Depends(get_db)):
    """Authenticate an existing player or administrator and issue a JWT."""
    user = (
        db.query(User)
        .filter(User.efootball_username == payload.efootball_username.strip())
        .first()
    )
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid eFootball username or password.",
        )

    token = create_access_token({"sub": str(user.id)})
    return TokenResponse(
        access_token=token,
        user=serialize_user(db, user),
    )


@router.get("/reset-password/validate")
def validate_reset_token_endpoint(
    request: Request,
    token: str = Query(..., min_length=1),
    db: Session = Depends(get_db),
):
    """Verify whether a password reset token is valid, unused, and unexpired."""
    client_ip = _get_client_ip(request)
    if not check_rate_limit(f"reset_validate:ip:{client_ip}", max_requests=20, window_seconds=900):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many verification attempts. Please try again later.",
        )

    record = get_valid_reset_token(db, token)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset link is invalid, expired, or has already been used.",
        )
    return {"valid": True}


@router.post("/reset-password")
def reset_password_endpoint(
    payload: ResetPasswordIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Validate reset token, enforce password matching & policy, and update user password."""
    client_ip = _get_client_ip(request)
    if not check_rate_limit(f"reset_submit:ip:{client_ip}", max_requests=10, window_seconds=900):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many password reset attempts. Please try again later.",
        )

    if payload.new_password != payload.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password and confirm password do not match.",
        )

    success = consume_reset_token_and_update_password(
        db, payload.token, payload.new_password
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset link is invalid, expired, or has already been used.",
        )

    return {
        "detail": "Your password has been reset successfully. You can now sign in with your new password."
    }


@router.get("/me", response_model=UserOut)
def get_me(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Return the authenticated user's profile and assigned team metadata."""
    return serialize_user(db, current_user)


@router.put("/me", response_model=UserOut)
def update_me(
    payload: UserProfileUpdateIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update the authenticated user's display name and/or eFootball username."""
    if payload.name is None and payload.efootball_username is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide at least one field to update.",
        )

    if payload.efootball_username is not None:
        existing = (
            db.query(User)
            .filter(
                User.efootball_username == payload.efootball_username,
                User.id != current_user.id,
            )
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An account with this eFootball username already exists.",
            )
        current_user.efootball_username = payload.efootball_username

    if payload.name is not None:
        current_user.name = payload.name

    db.commit()
    db.refresh(current_user)
    invalidate_prefix("leaderboard:", "standings:", "matches:", "my_current:")
    return serialize_user(db, current_user)

