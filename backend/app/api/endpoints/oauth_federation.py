"""OAuth 2.1 + PKCE S256 client endpoints for federated sign-in with Gene Curator."""

import base64
import hashlib
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from jwt.exceptions import PyJWTError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.endpoints.auth import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.logging import get_logger
from app.core.orcid import validate_orcid
from app.core.security import (
    create_access_token,
    create_refresh_token,
    get_password_hash,
    hash_token,
    is_current_password_key,
    password_key,
)
from app.models.expert_review import UserIdentity
from app.models.user import REVIEWER_ROLES, User
from app.services import gene_curator_client, user_invites
from app.services.settings_service import runtime_int

logger = get_logger(__name__)

router = APIRouter(prefix="/api/auth/oauth", tags=["Authentication - OAuth Federation"])

_TX_COOKIE = "kgdb_oauth_tx"
_TX_TTL_SECONDS = 600
_HANDOFF_TTL_SECONDS = 60
_USED_HANDOFF_JTIS: dict[str, float] = {}  # of this process; the API runs in one
_HANDOFF_LOCK = threading.Lock()


class OAuthProviderInfo(BaseModel):
    id: str
    name: str
    authorize_url: str


class OAuthProvidersResponse(BaseModel):
    providers: list[OAuthProviderInfo]


class LinkedIdentityResponse(BaseModel):
    provider: str
    subject: str
    email: str | None = None
    linked_at: datetime
    external_metadata: dict[str, Any] | None = None


class OAuthExchangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=16, max_length=2048)


class OAuthLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    next: str = Field("/profile", max_length=500)


class OAuthLinkResponse(BaseModel):
    authorization_url: str


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _sign_token(payload: dict[str, Any], ttl_seconds: int) -> str:
    now = datetime.now(UTC)
    data = {
        **payload,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    return str(
        jwt.encode(
            data,
            settings.JWT_SECRET_KEY.get_secret_value(),
            algorithm=settings.JWT_ALGORITHM,
        )
    )


def _decode_token(token: str, expected_type: str) -> dict[str, Any] | None:
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY.get_secret_value(),
            algorithms=[settings.JWT_ALGORITHM],
        )
    except PyJWTError:
        return None
    if payload.get("type") != expected_type:
        return None
    return dict(payload)


def _safe_next_path(next_path: str | None, default: str = "/reviews") -> str:
    if next_path and next_path.startswith("/") and not next_path.startswith("//"):
        return next_path
    return default


def _use_handoff(jti: str, expires: float) -> bool:
    """Mark a login code as used; False if it was used before. Requests run in threads."""
    now = time.time()
    with _HANDOFF_LOCK:
        for used in [j for j, exp in _USED_HANDOFF_JTIS.items() if exp <= now]:
            del _USED_HANDOFF_JTIS[used]
        if jti in _USED_HANDOFF_JTIS:
            return False
        _USED_HANDOFF_JTIS[jti] = expires
        return True


def _is_our_scope(scope: dict[str, Any]) -> bool:
    if settings.GENE_CURATOR_SCOPE_ID:
        return str(scope.get("scope_id", "")).lower() == settings.GENE_CURATOR_SCOPE_ID.lower()
    return scope.get("scope_name") == "kidney-genetics"


def _map_gc_role(userinfo: dict[str, Any]) -> str:
    """Role of a new account: curator at most, KGDB admins are only made in KGDB.

    Only a role in the kidney-genetics scope counts: Gene Curator hosts other projects too.
    """
    scopes = userinfo.get("scopes") or []
    scope_roles = {
        str(s.get("role", "")).lower() for s in scopes if isinstance(s, dict) and _is_our_scope(s)
    }
    if userinfo.get("role") == "admin" or "admin" in scope_roles or "curator" in scope_roles:
        return "curator"
    if "reviewer" in scope_roles:
        return "reviewer"
    return "viewer"


_SIGN_IN_AND_LINK = (
    "A KGDB account with this email address or ORCID already exists. Sign in to KGDB with your "
    "password, then link your Gene Curator account from your profile."
)


def _match_unlinked_account(
    db: Session, *, email: str | None, email_verified: bool, orcid: str | None
) -> User | None:
    """Return the account an unlinked Gene Curator login may take over, or None if none matches.

    Only a verified email may select an account, never one with a staff role or a Gene Curator
    link of its own. Anything else that matches (an ORCID is self-declared on both sides) needs a KGDB sign-in and an explicit
    link, and must not create a second account for the same person either.
    """
    matches = (
        db.query(User)
        .filter(
            or_(
                func.lower(User.email) == email if email else False,
                User.orcid == orcid if orcid else False,
            )
        )
        .all()
    )
    if not matches:
        return None
    user: User = matches[0]
    if (
        len(matches) == 1
        and email_verified
        and user.email.lower() == email
        and user.role not in REVIEWER_ROLES
        and not user.is_admin
        and not db.query(UserIdentity.id)
        .filter(UserIdentity.user_id == user.id, UserIdentity.provider == "gene_curator")
        .first()
    ):
        return user
    raise ValueError(_SIGN_IN_AND_LINK)


def _keep_opening_mark(link: UserIdentity, meta: dict[str, Any]) -> dict[str, Any]:
    key = user_invites.OPENED_WITH_EMAIL
    old = link.external_metadata or {}
    return {**meta, key: old[key]} if key in old else meta


def _resolve_or_create_user(
    db: Session,
    *,
    userinfo: dict[str, Any],
    mode: str,
    link_user_id: int | None,
    link_session: dict[str, Any],
) -> User:
    sub = str(userinfo.get("sub") or "").strip()
    if not sub:
        raise ValueError("Gene Curator userinfo did not return a subject identifier")
    email = str(userinfo.get("email") or "").strip().lower() or None
    full_name = str(userinfo.get("name") or "").strip() or None
    raw_orcid = userinfo.get("orcid_id")
    orcid: str | None = None
    if isinstance(raw_orcid, str) and raw_orcid.strip():
        try:
            orcid = validate_orcid(raw_orcid)
        except ValueError:
            orcid = None
    affiliation = str(userinfo.get("institution") or "").strip() or None
    meta = {
        "name": full_name,
        "role": userinfo.get("role"),
        "scopes": userinfo.get("scopes") or [],
    }

    existing_link = (
        db.query(UserIdentity)
        .filter(UserIdentity.provider == "gene_curator", UserIdentity.subject == sub)
        .first()
    )

    if mode == "link" and link_user_id is not None:
        target = (
            db.query(User)
            .filter(User.id == link_user_id, User.is_active.is_(True))
            .with_for_update()
            .first()
        )
        if target is None:
            raise ValueError("Signed-in KGDB account not found")
        if not is_current_password_key(link_session, target.hashed_password):
            raise ValueError("The password has changed. Please sign in again, then link")
        if existing_link is not None and existing_link.user_id != target.id:
            raise ValueError("This Gene Curator account is already linked to another KGDB user")
        if existing_link is None:
            db.add(
                UserIdentity(
                    user_id=target.id,
                    provider="gene_curator",
                    subject=sub,
                    email=email,
                    external_metadata=meta,
                )
            )
        else:
            existing_link.email = email or existing_link.email
            existing_link.external_metadata = _keep_opening_mark(existing_link, meta)
        if orcid and not target.orcid:
            target.orcid = orcid
        if affiliation and not target.affiliation:
            target.affiliation = affiliation
        db.commit()
        db.refresh(target)
        return target

    # 1. Immutable provider + subject match (primary OIDC standard)
    user: User | None = None
    if existing_link is not None:
        # Wait for a password reset that is taking the account away from this identity
        user = db.query(User).filter(User.id == existing_link.user_id).with_for_update().first()
        if not db.query(UserIdentity.id).filter(UserIdentity.id == existing_link.id).first():
            raise ValueError(_SIGN_IN_AND_LINK)
        if user is not None:
            existing_link.email = email or existing_link.email
            existing_link.external_metadata = _keep_opening_mark(existing_link, meta)

    # 2. Verified email match against an existing KGDB account without a staff role
    email_verified = userinfo.get("email_verified") is True
    if user is None:
        user = _match_unlinked_account(db, email=email, email_verified=email_verified, orcid=orcid)

    # 3. Provision a new KGDB account for an active Gene Curator user
    if user is None:
        if not email:
            raise ValueError("Gene Curator account has no email claim; cannot provision KGDB user")
        user = User(
            email=email,
            username=user_invites.unique_username(db, email, fallback="curator"),
            hashed_password=get_password_hash(secrets.token_urlsafe(32)),
            full_name=full_name,
            orcid=orcid,
            affiliation=affiliation,
            role=_map_gc_role(userinfo),
            is_active=True,
            is_verified=email_verified,
            is_admin=False,
        )
        db.add(user)
        db.flush()
        if not email_verified:
            meta[user_invites.OPENED_WITH_EMAIL] = email

    if not user.is_active:
        raise ValueError("This KGDB account is inactive")

    if orcid and not user.orcid:
        user.orcid = orcid
    if affiliation and not user.affiliation:
        user.affiliation = affiliation

    if existing_link is None:
        db.add(
            UserIdentity(
                user_id=user.id,
                provider="gene_curator",
                subject=sub,
                email=email,
                external_metadata=meta,
            )
        )

    user.last_login = datetime.now(UTC)
    db.commit()
    db.refresh(user)
    return user


@router.get("/providers", response_model=OAuthProvidersResponse)
def list_oauth_providers() -> OAuthProvidersResponse:
    """Return enabled federated sign-in providers (public endpoint for Login UI)."""
    providers: list[OAuthProviderInfo] = []
    if gene_curator_client.is_oauth_configured():
        providers.append(
            OAuthProviderInfo(
                id="gene_curator",
                name="Gene Curator",
                authorize_url="/api/auth/oauth/gene-curator/start",
            )
        )
    return OAuthProvidersResponse(providers=providers)


@router.get("/identities", response_model=list[LinkedIdentityResponse])
def list_my_identities(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[LinkedIdentityResponse]:
    """Return external federated identities linked to the signed-in user."""
    rows = (
        db.query(UserIdentity)
        .filter(UserIdentity.user_id == current_user.id)
        .order_by(UserIdentity.linked_at.asc())
        .all()
    )
    return [
        LinkedIdentityResponse(
            provider=r.provider,
            subject=r.subject,
            email=r.email,
            linked_at=r.linked_at,
            external_metadata=r.external_metadata,
        )
        for r in rows
    ]


@router.delete("/identities/{provider}", status_code=status.HTTP_204_NO_CONTENT)
def unlink_my_identity(
    provider: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Unlink an external identity from the signed-in user."""
    if user_invites.opened_on_unverified_email(db, current_user):
        # The link is this account's only sign-in, and the mark of its unproven address
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account was opened through Gene Curator, so the link cannot be removed",
        )
    deleted = (
        db.query(UserIdentity)
        .filter(UserIdentity.user_id == current_user.id, UserIdentity.provider == provider)
        .delete()
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Linked identity not found"
        )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _begin_authorization(
    *, mode: Literal["login", "link"], next_path: str, link_user: User | None = None
) -> tuple[str, str]:
    """Return the Gene Curator authorize URL and the signed transaction for the cookie."""
    gc_public = gene_curator_client.public_base_url()
    if not gene_curator_client.is_oauth_configured() or not gc_public:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Gene Curator sign-in is not configured on this server",
        )
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    tx_jwt = _sign_token(
        {
            "type": "oauth_tx",
            "state": state,
            "code_verifier": verifier,
            "mode": mode,
            "next": next_path,
            "link_user_id": link_user.id if link_user else None,
            "pwd": password_key(link_user.hashed_password) if link_user else None,
        },
        _TX_TTL_SECONDS,
    )
    params = urlencode(
        {
            "response_type": "code",
            "client_id": settings.GENE_CURATOR_OAUTH_CLIENT_ID,
            "redirect_uri": gene_curator_client.oauth_redirect_uri(),
            "scope": settings.GENE_CURATOR_OAUTH_SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{gc_public}/authorize?{params}", tx_jwt


def _set_tx_cookie(response: Response, tx_jwt: str) -> None:
    response.set_cookie(
        key=_TX_COOKIE,
        value=tx_jwt,
        max_age=_TX_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
    )


@router.get("/gene-curator/start")
def start_gene_curator_oauth(
    mode: Literal["login"] = Query("login"),
    next_path: str = Query("/reviews", alias="next"),
) -> RedirectResponse:
    """Start an OAuth 2.1 + PKCE S256 sign-in against Gene Curator."""
    url, tx_jwt = _begin_authorization(mode=mode, next_path=_safe_next_path(next_path))
    response = RedirectResponse(url=url, status_code=302)
    _set_tx_cookie(response, tx_jwt)
    return response


@router.post("/gene-curator/link", response_model=OAuthLinkResponse)
def link_gene_curator_account(
    body: OAuthLinkRequest,
    response: Response,
    current_user: User = Depends(get_current_user),
) -> OAuthLinkResponse:
    """Start linking a Gene Curator account to the signed-in user.

    The browser then goes to the returned URL. The session token stays in the request header,
    so it never reaches a URL, a proxy log or the browser history.
    """
    url, tx_jwt = _begin_authorization(
        mode="link",
        next_path=_safe_next_path(body.next, default="/profile"),
        link_user=current_user,
    )
    _set_tx_cookie(response, tx_jwt)
    return OAuthLinkResponse(authorization_url=url)


@router.get("/gene-curator/callback")
def gene_curator_oauth_callback(
    request: Request,
    code: str | None = Query(None),
    state: str | None = Query(None),
    error: str | None = Query(None),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Handle Gene Curator OAuth callback, verify PKCE + state, and issue one-time handoff."""
    site_url = settings.SITE_URL.rstrip("/")

    def _error_redirect(msg: str, target_path: str = "/login") -> RedirectResponse:
        resp = RedirectResponse(
            url=f"{site_url}{target_path}?{urlencode({'oauth_error': msg})}",
            status_code=302,
        )
        resp.delete_cookie(_TX_COOKIE)
        return resp

    raw_cookie = request.cookies.get(_TX_COOKIE)
    tx = _decode_token(raw_cookie, "oauth_tx") if raw_cookie else None
    if tx is None:
        return _error_redirect("Sign-in session expired. Please try again.")

    mode = str(tx.get("mode") or "login")
    target_error_path = "/profile" if mode == "link" else "/login"

    if error:
        return _error_redirect(f"Gene Curator sign-in was cancelled ({error}).", target_error_path)
    if not code or not state or not secrets.compare_digest(state, str(tx.get("state") or "")):
        return _error_redirect("Invalid OAuth state. Please try again.", target_error_path)

    try:
        token_data = gene_curator_client.exchange_oauth_code(
            code=code,
            code_verifier=str(tx["code_verifier"]),
            redirect_uri=gene_curator_client.oauth_redirect_uri(),
        )
        access_token = str(token_data.get("access_token") or "")
        if not access_token:
            return _error_redirect(
                "Gene Curator did not return an access token.", target_error_path
            )
        userinfo = gene_curator_client.fetch_userinfo(access_token)
        user = _resolve_or_create_user(
            db,
            userinfo=userinfo,
            mode=mode,
            link_user_id=tx.get("link_user_id"),
            link_session=tx,
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.sync_warning("Gene Curator OAuth callback failed", error=str(exc))
        return _error_redirect(str(exc), target_error_path)

    if mode == "link":
        next_path = _safe_next_path(tx.get("next"), default="/profile")
        separator = "&" if "?" in next_path else "?"
        resp = RedirectResponse(
            url=f"{site_url}{next_path}{separator}oauth_linked=gene_curator",
            status_code=302,
        )
        resp.delete_cookie(_TX_COOKIE)
        return resp

    handoff_code = _sign_token(
        {
            "type": "oauth_handoff",
            "jti": secrets.token_urlsafe(16),
            "user_id": user.id,
            "pwd": password_key(user.hashed_password),
        },
        _HANDOFF_TTL_SECONDS,
    )
    next_path = _safe_next_path(tx.get("next"))
    resp = RedirectResponse(
        url=f"{site_url}/login?{urlencode({'oauth_code': handoff_code, 'next': next_path})}",
        status_code=302,
    )
    resp.delete_cookie(_TX_COOKIE)
    return resp


@router.post("/exchange")
def exchange_oauth_handoff(
    body: OAuthExchangeRequest,
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Exchange a short-lived single-use OAuth handoff code for KGDB JWT session tokens."""
    payload = _decode_token(body.code, "oauth_handoff")
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="OAuth login code is invalid or expired",
        )
    jti = str(payload.get("jti") or "")
    expires = float(payload.get("exp") or (time.time() + _HANDOFF_TTL_SECONDS))
    if not jti or not _use_handoff(jti, expires):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="OAuth login code has already been used",
        )

    user_id = payload.get("user_id")
    user = (
        db.query(User)
        .filter(User.id == user_id, User.is_active.is_(True))
        .with_for_update()
        .first()
    )
    if user is None or not is_current_password_key(payload, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Associated user account is unavailable",
        )

    permissions = user.get_permissions()
    expires_minutes = runtime_int(db, "security.jwt_expire_minutes")
    access_token = create_access_token(
        subject=user.username,
        expires_delta=timedelta(minutes=expires_minutes),
        role=user.role,
        permissions=permissions,
        hashed_password=user.hashed_password,
    )
    refresh_token_str = create_refresh_token(subject=user.username)
    user.last_login = datetime.now(UTC)
    user.failed_login_attempts = 0
    user.locked_until = None
    user.refresh_token = hash_token(refresh_token_str)
    db.commit()

    json_response = JSONResponse(
        content={
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": expires_minutes * 60,
        }
    )
    json_response.set_cookie(
        key="refresh_token",
        value=refresh_token_str,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        path="/api/auth",
    )
    return json_response
