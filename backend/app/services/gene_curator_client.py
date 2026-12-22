"""Thin HTTP client for Gene Curator federation (OIDC, scope provisioning, comment sync)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_TIMEOUT = 15.0


@dataclass(frozen=True)
class GeneCuratorProvisionResult:
    """Outcome of provisioning/inviting a KGDB user in Gene Curator."""

    # not_configured | provisioned | linked_existing | link_required | already_member | error
    status: str
    gc_user_id: str | None = None
    created: bool = False
    setup_url: str | None = None
    detail: str | None = None


def api_base_url() -> str | None:
    url = settings.GENE_CURATOR_BASE_URL
    return url.rstrip("/") if url else None


def public_base_url() -> str | None:
    url = settings.GENE_CURATOR_PUBLIC_URL or settings.GENE_CURATOR_BASE_URL
    return url.rstrip("/") if url else None


def oauth_redirect_uri() -> str:
    if settings.GENE_CURATOR_OAUTH_REDIRECT_URI:
        return settings.GENE_CURATOR_OAUTH_REDIRECT_URI
    return f"{settings.SITE_URL.rstrip('/')}/api/auth/oauth/gene-curator/callback"


def is_oauth_configured() -> bool:
    return bool(api_base_url() and public_base_url() and settings.GENE_CURATOR_OAUTH_CLIENT_ID)


def is_provisioning_configured() -> bool:
    has_creds = bool(
        (settings.GENE_CURATOR_ADMIN_EMAIL and settings.GENE_CURATOR_ADMIN_PASSWORD)
        or settings.GENE_CURATOR_SERVICE_TOKEN
    )
    return bool(api_base_url() and settings.GENE_CURATOR_SCOPE_ID and has_creds)


def is_comment_sync_configured() -> bool:
    has_creds = bool(
        settings.GENE_CURATOR_SERVICE_TOKEN
        or (settings.GENE_CURATOR_ADMIN_EMAIL and settings.GENE_CURATOR_ADMIN_PASSWORD)
    )
    return bool(api_base_url() and has_creds)


def _get_service_auth_header(client: httpx.Client, *, prefer_session: bool = False) -> str | None:
    """Return a Bearer token header for Gene Curator backend calls."""
    base = api_base_url()
    if not base:
        return None

    def _session_login() -> str | None:
        if not (settings.GENE_CURATOR_ADMIN_EMAIL and settings.GENE_CURATOR_ADMIN_PASSWORD):
            return None
        resp = client.post(
            f"{base}/api/v1/auth/login",
            json={
                "email": settings.GENE_CURATOR_ADMIN_EMAIL,
                "password": settings.GENE_CURATOR_ADMIN_PASSWORD.get_secret_value(),
            },
        )
        if resp.status_code == 200:
            token = resp.json().get("access_token")
            if isinstance(token, str) and token:
                return f"Bearer {token}"
        logger.sync_warning(
            "Gene Curator service-admin login failed",
            status_code=resp.status_code,
        )
        return None

    pat = (
        f"Bearer {settings.GENE_CURATOR_SERVICE_TOKEN.get_secret_value()}"
        if settings.GENE_CURATOR_SERVICE_TOKEN
        else None
    )

    if prefer_session:
        return _session_login() or pat
    return pat or _session_login()


def provision_scope_member(
    *,
    email: str,
    full_name: str | None,
    orcid: str | None,
    affiliation: str | None,
    role: str = "reviewer",
    auto_accept: bool = True,
) -> GeneCuratorProvisionResult:
    """Create or link a Gene Curator user and add them to the configured scope."""
    if not is_provisioning_configured():
        return GeneCuratorProvisionResult(
            status="not_configured",
            detail="Gene Curator integration is not configured on this server.",
        )

    base = api_base_url()
    scope_id = settings.GENE_CURATOR_SCOPE_ID
    assert base and scope_id

    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            auth_header = _get_service_auth_header(client, prefer_session=True)
            if not auth_header:
                return GeneCuratorProvisionResult(
                    status="error",
                    detail="Could not authenticate to Gene Curator.",
                )
            payload: dict[str, Any] = {
                "email": email,
                "role": role,
                "provision_user": True,
                "auto_accept": auto_accept,
            }
            if full_name:
                payload["name"] = full_name
            if orcid:
                payload["orcid_id"] = orcid
            if affiliation:
                payload["institution"] = affiliation

            resp = client.post(
                f"{base}/api/v1/scopes/{scope_id}/invitations",
                json=payload,
                headers={"Authorization": auth_header},
            )
            if resp.status_code in (200, 201):
                body = resp.json()
                # "user_created" or, as in the federation plan, "created"; without it, not created
                created = body.get("user_created", body.get("created")) is True
                return GeneCuratorProvisionResult(
                    status="provisioned" if created else "linked_existing",
                    gc_user_id=str(body.get("user_id")) if body.get("user_id") else None,
                    created=created,
                    setup_url=body.get("setup_url"),
                )

            detail = ""
            try:
                detail = str(resp.json().get("detail") or "")
            except Exception:
                detail = resp.text[:200]
            if resp.status_code == 400 and "already" in detail.lower():
                return GeneCuratorProvisionResult(
                    status="already_member",
                    detail=detail or "User is already a member of the Gene Curator scope.",
                )
            logger.sync_warning(
                "Gene Curator member provisioning returned error",
                status_code=resp.status_code,
                detail=detail,
            )
            return GeneCuratorProvisionResult(
                status="error",
                detail=detail or f"Gene Curator returned HTTP {resp.status_code}",
            )
    except httpx.HTTPError as exc:
        logger.sync_warning("Gene Curator provisioning request failed", error=str(exc))
        return GeneCuratorProvisionResult(
            status="error",
            detail="Could not reach Gene Curator API.",
        )


def push_review_comment(
    *,
    external_id: str | None,
    item_path: str,
    body: str,
    parent_external_id: str | None = None,
) -> str | None:
    """Best-effort mirror of a KGDB review comment to Gene Curator's review-comments API."""
    if not external_id or not is_comment_sync_configured():
        return None
    try:
        curation_uuid = str(UUID(external_id))
    except ValueError:
        return None

    base = api_base_url()
    assert base
    payload: dict[str, Any] = {
        "item_path": item_path[:500] or "general",
        "body": body[:2000],
        "kind": "query",
    }
    if parent_external_id:
        try:
            payload["parent_id"] = str(UUID(parent_external_id))
        except ValueError:
            pass

    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            auth_header = _get_service_auth_header(client, prefer_session=False)
            if not auth_header:
                return None
            resp = client.post(
                f"{base}/api/v1/curations/{curation_uuid}/review-comments",
                json=payload,
                headers={"Authorization": auth_header},
            )
            if resp.status_code == 201:
                created_id = resp.json().get("id")
                return str(created_id) if created_id else None
            logger.sync_warning(
                "Gene Curator comment sync skipped",
                status_code=resp.status_code,
                curation_id=curation_uuid,
            )
    except httpx.HTTPError as exc:
        logger.sync_warning("Gene Curator comment sync failed", error=str(exc))
    return None


def exchange_oauth_code(*, code: str, code_verifier: str, redirect_uri: str) -> dict[str, Any]:
    """Exchange a Gene Curator OAuth 2.1 authorization code + PKCE verifier for tokens."""
    base = api_base_url()
    client_id = settings.GENE_CURATOR_OAUTH_CLIENT_ID
    if not base or not client_id:
        raise ValueError("Gene Curator OAuth is not configured")

    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if settings.GENE_CURATOR_OAUTH_CLIENT_SECRET:
        form["client_secret"] = settings.GENE_CURATOR_OAUTH_CLIENT_SECRET.get_secret_value()

    with httpx.Client(timeout=_TIMEOUT) as client:
        resp = client.post(f"{base}/token", data=form)
        resp.raise_for_status()
        return dict(resp.json())


def fetch_userinfo(access_token: str) -> dict[str, Any]:
    """Fetch OIDC claims from Gene Curator /api/v1/oauth/userinfo."""
    base = api_base_url()
    if not base:
        raise ValueError("Gene Curator OAuth is not configured")
    with httpx.Client(timeout=_TIMEOUT) as client:
        resp = client.get(
            f"{base}/api/v1/oauth/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        return dict(resp.json())
