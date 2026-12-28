"""
Authentication endpoints for user login, registration, and token management
"""

import hmac
from datetime import datetime, timedelta, timezone
from functools import cache
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy import ColumnElement, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db, release_connection
from app.core.config import settings
from app.core.email import email_enabled, send_email
from app.core.exceptions import ResourceConflictError
from app.core.logging import get_logger
from app.core.logging.context import bind_context
from app.core.rate_limit import LIMIT_AUTH_LOGIN, LIMIT_AUTH_REFRESH, LIMIT_AUTH_REGISTER, limiter
from app.core.security import (
    create_access_token,
    create_refresh_token,
    generate_email_verification_token,
    generate_password_reset_token,
    get_password_hash,
    hash_reset_token,
    hash_token,
    is_current_password_key,
    validate_password_strength,
    verify_password,
    verify_token,
)
from app.models.user import REVIEWER_ROLES, User
from app.schemas.auth import (
    PasswordChange,
    PasswordReset,
    PasswordResetConfirm,
    ResendInviteResponse,
    Token,
    UserProfileUpdate,
    UserRegister,
    UserResponse,
    UserUpdate,
)
from app.services import notifications
from app.services.expert_review_service import free_ineligible_assignments
from app.services.settings_service import runtime_int
from app.services.user_invites import (
    INVITE_VALID_DAYS,
    hand_over_to_address_owner,
    refuse_unproven_account,
    release_disowned_identity,
    renew_invite_token,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

# OAuth2 schemes for token extraction
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


def _find_user(db: Session, username: str) -> User | None:
    user: User | None = db.execute(
        select(User).where(User.username == username)
    ).scalar_one_or_none()
    release_connection(db)  # role checks and the endpoint each wait for another thread
    return user


# Dependency to get current user from token. Async, because a context bound in a worker thread
# (where a plain function would run) does not reach the endpoint's log rows.
async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
    request: Request = None,  # type: ignore[assignment]  # FastAPI passes it; direct calls need not
) -> User:
    """Get current authenticated user from JWT token"""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # Verify token
    payload = verify_token(token, token_type="access")
    if payload is None:
        raise credentials_exception

    # Get user from database
    username = payload.get("sub")
    if username is None or not isinstance(username, str):
        raise credentials_exception

    user = await run_in_threadpool(_find_user, db, username)
    if user is None:
        raise credentials_exception

    # A new password ends the sessions of whoever held the account before
    if not is_current_password_key(payload, user.hashed_password):
        raise credentials_exception

    # A token issued before this account existed belonged to an earlier user of the name (#374)
    if payload.get("iat", 0) < int(user.created_at.timestamp()):
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive user")

    # For this request's log rows: the endpoint's through the context, the middleware's row
    # through request.state, because a context set here does not reach the middleware
    bind_context(user_id=user.id)
    if request is not None:
        request.state.user_id = user.id

    # A login lock stops password guessing; it does not end sessions already open (#374)
    return user


def _is_locked(user: User) -> bool:
    if not user.locked_until:
        return False
    locked_until = user.locked_until
    if locked_until.tzinfo is None:  # the column is naive UTC
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    return bool(locked_until > datetime.now(timezone.utc))


def _not_locked(now: datetime) -> ColumnElement[bool]:
    return or_(User.locked_until.is_(None), User.locked_until <= now)


def _email_is(email: str) -> ColumnElement[bool]:
    """Match an address case-insensitively: older accounts may hold upper-case letters."""
    return func.lower(User.email) == email.strip().lower()


def _record_failed_login(db: Session, user_id: int) -> tuple[int, datetime | None] | None:
    """Count one wrong password in a single UPDATE, so parallel guesses cannot share a count.

    Starts again at 1 once a lock has expired. Returns None while the account is locked:
    guesses then neither count nor extend the lock.
    Commits before returning: an await while holding the row lock would let a second login
    block the event loop on that row.
    """
    now = datetime.now(timezone.utc)
    max_attempts = runtime_int(db, "security.max_login_attempts")
    lockout = timedelta(minutes=runtime_int(db, "security.account_lockout_minutes"))
    attempts = case((User.locked_until.is_(None), User.failed_login_attempts + 1), else_=1)
    row = db.execute(
        update(User)
        .where(User.id == user_id, _not_locked(now))
        .values(
            failed_login_attempts=attempts,
            locked_until=case((attempts >= max_attempts, now + lockout), else_=None),
        )
        .returning(User.failed_login_attempts, User.locked_until)
        .execution_options(synchronize_session=False)
    ).first()
    db.commit()
    return (row[0], row[1]) if row else None


@cache
def _dummy_hash() -> str:
    return get_password_hash("not-a-real-password")


# Optional dependency - returns None if no auth
async def get_current_user_optional(
    token: str | None = Depends(oauth2_scheme_optional), db: Session = Depends(get_db)
) -> User | None:
    """Get current user if authenticated, None otherwise"""
    if not token:
        return None
    try:
        return await get_current_user(token, db)
    except HTTPException:
        return None


# PUBLIC ENDPOINTS


@router.post("/login", response_model=Token)
@limiter.limit(LIMIT_AUTH_LOGIN)
def login(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
) -> Any:
    """
    Login with username/email and password.
    Returns access and refresh tokens.
    """
    # Try to find user by username or email; an exact match wins over a case variant
    name = form_data.username
    user = db.execute(
        select(User)
        .where(or_(User.username == name, _email_is(name)))
        .order_by((User.username == name).desc(), (User.email == name).desc(), User.id)
        .limit(1)
    ).scalar_one_or_none()
    invalid = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect username/email or password",
        headers={"WWW-Authenticate": "Bearer"},
    )

    release_connection(db)  # not held during the password check

    # One bcrypt check every time, so timing shows neither unknown names nor locks (#374)
    target_hash = user.hashed_password if user else _dummy_hash()
    password_ok = verify_password(form_data.password, target_hash)
    # While locked every answer is a wrong password: guesses neither count nor tell (#374).
    # ponytail: anyone can still lock a known account for ACCOUNT_LOCKOUT_MINUTES; per-IP
    # throttling (LIMIT_AUTH_LOGIN) is what bounds guessing. Key the lock per IP if that bites.
    if user and _is_locked(user):
        raise invalid

    if not user or not password_ok:
        if user:
            username = user.username
            failure = _record_failed_login(db, user.id)
            if failure and failure[1]:
                logger.sync_warning(
                    "Account locked due to failed login attempts",
                    username=username,
                    attempts=failure[0],
                )
        raise invalid

    # Check if account is active
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is inactive")

    # Check if email is verified (optional, can be disabled)
    # if not user.is_verified:
    #     raise HTTPException(
    #         status_code=status.HTTP_403_FORBIDDEN,
    #         detail="Please verify your email before logging in"
    #     )

    # Create tokens
    expires_minutes = runtime_int(db, "security.jwt_expire_minutes")
    access_token = create_access_token(
        subject=user.username,
        expires_delta=timedelta(minutes=expires_minutes),
        role=user.role,
        permissions=user.get_permissions(),
        hashed_password=user.hashed_password,
    )
    refresh_token = create_refresh_token(subject=user.username)

    # Update user login info, unless a parallel guess has locked the account meanwhile
    now = datetime.now(timezone.utc)
    signed_in = db.execute(
        update(User)
        .where(
            User.id == user.id,
            User.hashed_password == user.hashed_password,  # not changed meanwhile either
            _not_locked(now),
        )
        .values(
            last_login=now,
            failed_login_attempts=0,
            locked_until=None,
            refresh_token=hash_token(refresh_token),
        )
        .returning(User.id)
        .execution_options(synchronize_session=False)
    ).first()
    db.commit()
    if signed_in is None:
        raise invalid

    logger.sync_info("User logged in successfully", username=user.username, role=user.role)

    from fastapi.responses import JSONResponse

    json_response = JSONResponse(
        content={
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": expires_minutes * 60,
        }
    )
    # secure=True requires HTTPS; disable in dev so cookies work on localhost
    json_response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="strict" if settings.secure_cookies else "lax",
        path="/api/auth",
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
    )
    return json_response


@router.post("/refresh", response_model=Token)
@limiter.limit(LIMIT_AUTH_REFRESH)
async def refresh_token(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Refresh access token using refresh token from HttpOnly cookie or request body.
    """
    # Lightweight CSRF check — SameSite handles most cases
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        raise HTTPException(status_code=403, detail="CSRF check failed")

    # Accept token from cookie first, then JSON body (backward compat)
    token = request.cookies.get("refresh_token")
    if not token:
        # Try to read from JSON body for backward compatibility
        try:
            body = await request.json()
            token = body.get("refresh_token") if isinstance(body, dict) else None
        except Exception:
            token = None
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No refresh token")

    return await run_in_threadpool(_refresh_access_token, db, token)


def _refresh_access_token(db: Session, token: str) -> dict[str, Any]:
    # Verify refresh token
    payload = verify_token(token, token_type="refresh")
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token"
        )

    username = payload.get("sub")
    result = db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()

    if not user or not hmac.compare_digest(user.refresh_token or "", hash_token(token)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token"
        )

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is inactive")

    # Create new access token
    expires_minutes = runtime_int(db, "security.jwt_expire_minutes")
    access_token = create_access_token(
        subject=user.username,
        expires_delta=timedelta(minutes=expires_minutes),
        role=user.role,
        permissions=user.get_permissions(),
        hashed_password=user.hashed_password,
    )
    release_connection(db)

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_minutes * 60,
    }


@router.post("/logout")
def logout(
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """
    Logout current user (invalidate refresh token and clear its cookie).
    """
    current_user.refresh_token = None
    db.commit()
    response.delete_cookie("refresh_token", path="/api/auth")

    logger.sync_info("User logged out", username=current_user.username)

    release_connection(db)
    return {"message": "Successfully logged out"}


@router.post("/forgot-password")
@limiter.limit("3/hour")
def forgot_password(
    request: Request,
    response: Response,
    body: PasswordReset,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """
    Email a one-hour password-reset link.
    Always returns the same message, sent after the response, to prevent email enumeration.
    """
    if not email_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Password reset by email is not available. Ask an administrator to reset it.",
        )

    user = db.execute(
        select(User)
        .where(_email_is(body.email))
        .order_by((User.email == body.email).desc(), User.is_active.desc(), User.id)
        .limit(1)
    ).scalar_one_or_none()

    if user and user.is_active:
        reset_token = generate_password_reset_token()
        user.password_reset_token = hash_reset_token(reset_token)
        user.password_reset_expires = datetime.now(timezone.utc) + timedelta(hours=1)
        db.commit()
        background_tasks.add_task(_send_reset_email, user.id, user.email, reset_token)

    release_connection(db)
    return {"message": "If an account with that email exists, a password reset link has been sent."}


async def _send_reset_email(user_id: int, email: str, token: str) -> None:
    link = f"{settings.SITE_URL}/reset-password?token={token}"
    try:
        await send_email(
            email,
            "Reset your Kidney-Genetics password",
            "Someone asked to reset the password for your Kidney-Genetics account.\n\n"
            f"Open this link within one hour to choose a new password:\n{link}\n\n"
            "If this wasn't you, ignore this email; your password stays the same.\n",
        )
        await logger.info("Password reset email sent", user_id=user_id)
    except Exception as e:  # the response is already sent; the admin sees it in the logs
        await logger.error("Password reset email failed", user_id=user_id, error=str(e))


@router.post("/reset-password")
@limiter.limit("10/hour")
def reset_password(
    request: Request,
    response: Response,
    body: PasswordResetConfirm,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """
    Reset password using reset token.
    """
    # Find user by reset token. Locked, so that no sign-in slips in before the old sessions end.
    result = db.execute(
        select(User)
        .where(
            User.password_reset_token == hash_reset_token(body.token),
            User.password_reset_expires > datetime.now(timezone.utc),
        )
        .with_for_update()
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired reset token"
        )

    # Validate new password
    is_valid, errors = validate_password_strength(body.new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Password validation failed: {', '.join(errors)}",
        )

    # Update password
    user.hashed_password = get_password_hash(body.new_password)
    user.refresh_token = None  # revoke existing sessions (#290)
    user.password_reset_token = None
    user.password_reset_expires = None
    user.failed_login_attempts = 0
    user.locked_until = None
    # The link was mailed to the account's address
    handed_over = hand_over_to_address_owner(db, user)
    db.commit()
    if handed_over:
        _free_reviews(db)

    logger.sync_info("Password reset completed", username=user.username)

    release_connection(db)
    return {"message": "Password has been reset successfully"}


# PROTECTED ENDPOINTS (Require authentication)


def _user_response(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        orcid=user.orcid,
        affiliation=user.affiliation,
        display_consent=bool(user.display_consent),
        clinical_groups=user.clinical_groups,
        role=user.role,
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_verified=user.is_verified,
        last_login=user.last_login,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    current_user: User = Depends(get_current_user),
) -> UserResponse:
    """
    Get current user information.
    """
    return _user_response(current_user)


@router.patch("/me", response_model=UserResponse)
def update_current_user_profile(
    profile: UserProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Update the signed-in user's public credit preferences (ORCID, affiliation, consent)."""
    updates = profile.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(current_user, field, value)
    db.commit()
    db.refresh(current_user)
    release_connection(db)
    return _user_response(current_user)


@router.post("/change-password")
def change_password(
    request: PasswordChange,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """
    Change password for current user.
    """
    # Verify current password
    if not verify_password(request.current_password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect current password"
        )

    # Validate new password
    is_valid, errors = validate_password_strength(request.new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Password validation failed: {', '.join(errors)}",
        )

    # Update password
    current_user.hashed_password = get_password_hash(request.new_password)
    current_user.refresh_token = None  # revoke existing sessions (#290)
    current_user.password_reset_token = None  # an older reset link must not undo it (#374)
    current_user.password_reset_expires = None
    db.commit()
    response.delete_cookie("refresh_token", path="/api/auth")

    logger.sync_info("Password changed", username=current_user.username)

    release_connection(db)
    return {"message": "Password changed successfully"}


# ADMIN ENDPOINTS


@router.post("/register", response_model=UserResponse)
@limiter.limit(LIMIT_AUTH_REGISTER)
def register_user(
    request: Request,
    response: Response,
    user_data: UserRegister,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserResponse:
    """
    Register a new user (admin only).
    """
    # Check if current user is admin
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can register new users"
        )

    # Check if username already exists
    result = db.execute(select(User).where(User.username == user_data.username))
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Username already registered"
        )

    # Check if email already exists
    if db.execute(select(User.id).where(_email_is(user_data.email)).limit(1)).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
        )

    # Validate password
    is_valid, errors = validate_password_strength(user_data.password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Password validation failed: {', '.join(errors)}",
        )

    # Create new user
    hashed_password = get_password_hash(user_data.password)
    new_user = User(
        email=user_data.email,
        username=user_data.username,
        hashed_password=hashed_password,
        full_name=user_data.full_name,
        role=user_data.role,
        is_active=True,
        is_verified=True,  # Admin-created users are pre-verified
        is_admin=(user_data.role == "admin"),
        email_verification_token=generate_email_verification_token(),
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    logger.sync_info(
        "New user registered",
        username=new_user.username,
        role=new_user.role,
        registered_by=current_user.username,
    )
    release_connection(db)

    return _user_response(new_user)


@router.get("/users", response_model=list[UserResponse])
def list_users(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> list[UserResponse]:
    """
    List all users (admin only).
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can list users"
        )

    result = db.execute(select(User))
    users = result.scalars().all()

    release_connection(db)

    return [_user_response(user) for user in users]


def _free_reviews(db: Session) -> None:
    """Return the open reviews of users who may no longer review to the pool."""
    free_ineligible_assignments(db)
    db.commit()


@router.put("/users/{user_id}", response_model=UserResponse)
def update_user(
    user_id: int,
    user_update: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserResponse:
    """
    Update user information (admin only).
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can update users"
        )

    # Get user to update. Locked: a reset link requested meanwhile must not outlive a new address.
    result = db.execute(select(User).where(User.id == user_id).with_for_update())
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Don't allow admin to remove their own admin role or deactivate themselves (last admin, #374)
    if user.id == current_user.id and user_update.role and user_update.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot remove your own admin role"
        )
    if user.id == current_user.id and user_update.is_active is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot deactivate your own account"
        )
    ranks = ("viewer", *REVIEWER_ROLES)
    old_rank = ranks.index(user.role) if user.role in ranks else 0
    promoted = user_update.role in ranks and ranks.index(user_update.role) > old_rank
    if promoted or (user_update.is_verified and not user.is_verified):
        refuse_unproven_account(db, user)
    # A new role or a deactivation also ends the user's sessions; re-login picks it up (#374)
    if (user_update.role not in (None, user.role)) or (
        user_update.is_active not in (None, user.is_active)
    ):
        user.refresh_token = None

    old_email = user.email

    # Update fields if provided
    if user_update.email is not None:
        # Check if email already exists
        taken = select(User.id).where(_email_is(user_update.email), User.id != user_id).limit(1)
        if db.execute(taken).first():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Email already in use"
            )
        user.email = user_update.email

    if user_update.full_name is not None:
        user.full_name = user_update.full_name

    for field in ("orcid", "affiliation", "display_consent", "clinical_groups"):
        if field in user_update.model_fields_set:
            val = getattr(user_update, field)
            setattr(
                user,
                field,
                sorted(set(val)) if field == "clinical_groups" and val is not None else val,
            )

    if user_update.role is not None:
        user.role = user_update.role
        user.is_admin = user_update.role == "admin"

    if user_update.is_active is not None:
        user.is_active = user_update.is_active

    if user_update.is_verified is not None:
        user.is_verified = user_update.is_verified

    if user.email.lower() != old_email.lower():
        release_disowned_identity(db, user)
        # An invite or reset link mailed to the old address must not open the account
        user.password_reset_token = None
        user.password_reset_expires = None
    db.commit()
    if not user.is_active or user.role not in REVIEWER_ROLES:
        _free_reviews(db)
    db.refresh(user)

    logger.sync_info("User updated", username=user.username, updated_by=current_user.username)
    release_connection(db)

    return _user_response(user)


@router.post("/users/{user_id}/invite", response_model=ResendInviteResponse)
def resend_invite(
    user_id: int,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ResendInviteResponse:
    """
    Email an existing account a new set-password link (admin only).

    It replaces any earlier link; the current password works until the new link is used.
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can invite users"
        )

    # Locked: the link must go to the address the account has when the token is stored
    user = db.execute(select(User).where(User.id == user_id).with_for_update()).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    # Without email the admin gets the link, which would open another admin's account
    if user.role == "admin" or user.is_admin:
        raise ResourceConflictError("User", "Admins cannot be invited again")
    if not user.is_active:
        raise ResourceConflictError("User", f"{user.email} belongs to a deactivated account")
    refuse_unproven_account(db, user)

    link = f"{settings.SITE_URL}/reset-password?token={renew_invite_token(user)}"
    db.commit()

    text = (
        f"Hello {user.full_name or user.username},\n\n"
        "Here is a new link to set your password for the Kidney-Genetics Database. "
        f"It is valid for {INVITE_VALID_DAYS} days and replaces any earlier link:\n{link}\n"
    )
    if user.role in REVIEWER_ROLES:
        text += f"\nOnce signed in, open {settings.SITE_URL}/reviews to view your review queue.\n"
    notifications.send_transactional(
        user.email, "[Kidney-Genetics] Your new sign-in link", text, background_tasks
    )
    logger.sync_info("User invited again", username=user.username, invited_by=current_user.username)
    return ResendInviteResponse(email=user.email, invite_url=None if email_enabled() else link)


@router.delete("/users/{user_id}")
def delete_user(
    user_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> dict[str, str]:
    """
    Delete a user (admin only).
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can delete users"
        )

    # Prevent self-deletion
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot delete your own account"
        )

    # Get user to delete
    result = db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Foreign keys keep curation, review, backup and settings history: whoever made some stays
    username = user.username
    db.delete(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Other records (curation, reviews, backups, releases or settings changes) refer "
                "to this user; deactivate the account instead"
            ),
        ) from exc

    logger.sync_info("User deleted", username=username, deleted_by=current_user.username)

    release_connection(db)
    return {"message": f"User {username} deleted successfully"}
