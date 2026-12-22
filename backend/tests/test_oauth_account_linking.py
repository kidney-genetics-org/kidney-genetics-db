"""Which KGDB account a Gene Curator sign-in may open, and how accounts get linked."""

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import ResourceConflictError
from app.core.security import create_access_token
from app.models.expert_review import UserIdentity
from app.models.user import User
from app.services import user_invites
from app.services.gene_curator_client import GeneCuratorProvisionResult
from tests.fixtures.auth import get_or_create_user

ORCID = "0000-0002-1825-0097"
CLIENT = "app.services.gene_curator_client"


@pytest.fixture(autouse=True)
def _gene_curator_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GENE_CURATOR_BASE_URL", "http://gc.local:8051")
    monkeypatch.setattr(settings, "GENE_CURATOR_PUBLIC_URL", "http://gc.local:8051")
    monkeypatch.setattr(settings, "GENE_CURATOR_OAUTH_CLIENT_ID", "kgdb-client-1")


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


def _user(db: Session, name: str, role: str) -> User:
    return get_or_create_user(db, name, f"{name}@example.org", "Pw-Link-1!", role)


def _users(db: Session) -> int:
    return db.query(func.count(User.id)).scalar() or 0


def _linked_to(db: Session, sub: str) -> int | None:
    return db.query(UserIdentity.user_id).filter(UserIdentity.subject == sub).scalar()


Callback = Callable[[dict[str, Any]], Awaitable[dict[str, list[str]]]]


@pytest.fixture
def sign_in(async_client: AsyncClient) -> Callback:
    """Run the whole sign-in as the given Gene Curator user; returns the redirect's query."""

    async def run(userinfo: dict[str, Any]) -> dict[str, list[str]]:
        start = await async_client.get("/api/auth/oauth/gene-curator/start")
        return parse_qs(urlparse(await _callback(async_client, start, userinfo)).query)

    return run


async def _callback(client: AsyncClient, begun: Response, userinfo: dict[str, Any]) -> str:
    url = begun.headers.get("location") or begun.json()["authorization_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    with (
        patch(f"{CLIENT}.exchange_oauth_code", return_value={"access_token": "gc"}),
        patch(f"{CLIENT}.fetch_userinfo", return_value=userinfo),
    ):
        resp = await client.get(f"/api/auth/oauth/gene-curator/callback?code=c&state={state}")
    assert resp.status_code == 302
    return resp.headers["location"]


@pytest.mark.integration
@pytest.mark.parametrize("role", ["reviewer", "curator", "admin", "viewer"])
async def test_a_matching_orcid_never_opens_an_account(
    sign_in: Callback, db_session: Session, role: str
) -> None:
    victim = _user(db_session, "link_orcid", role)
    victim.orcid = ORCID
    db_session.commit()
    before = _users(db_session)

    query = await sign_in(
        {"sub": "gc-m", "email": "m@evil.test", "email_verified": True, "orcid_id": ORCID}
    )
    assert "oauth_code" not in query
    assert "link your Gene Curator account from your profile" in query["oauth_error"][0]
    assert _linked_to(db_session, "gc-m") is None
    assert _users(db_session) == before  # and no second account for that person


@pytest.mark.integration
@pytest.mark.parametrize(
    ("role", "claim"),
    [
        ("reviewer", {"email_verified": True}),
        ("curator", {"email_verified": True}),
        ("admin", {"email_verified": True}),
        ("viewer", {"email_verified": False}),
        ("viewer", {"email_verified": "true"}),
        ("viewer", {}),
    ],
)
async def test_email_match_is_refused_for_staff_or_when_unverified(
    sign_in: Callback, db_session: Session, role: str, claim: dict[str, Any]
) -> None:
    victim = _user(db_session, "link_mail", role)
    before = _users(db_session)
    query = await sign_in({"sub": "gc-e", "email": victim.email.upper(), **claim})
    assert "oauth_code" not in query
    assert "already exists" in query["oauth_error"][0]
    assert _linked_to(db_session, "gc-e") is None
    assert _users(db_session) == before


@pytest.mark.integration
async def test_verified_email_links_an_existing_viewer(
    sign_in: Callback, db_session: Session
) -> None:
    viewer = _user(db_session, "link_viewer", "viewer")
    query = await sign_in({"sub": "gc-v", "email": viewer.email, "email_verified": True})
    assert "oauth_code" in query
    assert _linked_to(db_session, "gc-v") == viewer.id
    # From now on the subject identifies the account, whatever the claims say
    assert "oauth_code" in await sign_in({"sub": "gc-v", "email": "new@example.org"})


@pytest.mark.integration
@pytest.mark.parametrize("verified", [True, False])
async def test_a_gene_curator_admin_becomes_a_curator_at_most(
    sign_in: Callback, db_session: Session, verified: bool
) -> None:
    query = await sign_in(
        {
            "sub": "gc-a",
            "email": "gc.admin@example.org",
            "email_verified": verified,
            "role": "admin",
            "scopes": [{"role": "admin"}],
        }
    )
    assert "oauth_code" in query
    user = db_session.query(User).filter(User.email == "gc.admin@example.org").one()
    assert user.role == "curator"
    assert user.is_admin is False
    assert user.is_verified is verified


@pytest.mark.integration
async def test_invited_reviewer_signs_in_through_the_provisioned_link(
    async_client: AsyncClient,
    sign_in: Callback,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The invitation stores the Gene Curator subject, so no email or ORCID match is needed."""
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    admin = _user(db_session, "link_admin", "admin")
    with patch(
        f"{CLIENT}.provision_scope_member",
        return_value=GeneCuratorProvisionResult(status="provisioned", gc_user_id="gc-inv"),
    ):
        invited = await async_client.post(
            "/api/admin/reviews/invite",
            headers=_bearer(admin),
            json={
                "full_name": "Dr. Invited",
                "email": "Invited.Rev@example.org",
                "orcid": ORCID,
                "clinical_groups": ["cakut"],
                "provision_gene_curator": True,
            },
        )
    assert invited.status_code == 201, invited.text

    query = await sign_in(
        {"sub": "gc-inv", "email": "invited.rev@example.org", "orcid_id": ORCID, "role": "user"}
    )
    tokens = await async_client.post(
        "/api/auth/oauth/exchange", json={"code": query["oauth_code"][0]}
    )
    me = await async_client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {tokens.json()['access_token']}"}
    )
    assert me.json()["id"] == invited.json()["user_id"]
    assert me.json()["role"] == "reviewer"

    # The stored refresh token is a hash, and the cookie still refreshes the session
    stored = db_session.query(User.refresh_token).filter(User.id == me.json()["id"]).scalar()
    assert stored != tokens.cookies["refresh_token"]
    again = await async_client.post(
        "/api/auth/refresh", headers={"X-Requested-With": "XMLHttpRequest"}
    )
    assert again.status_code == 200, again.text


@pytest.mark.integration
async def test_staff_link_from_their_profile(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    curator = _user(db_session, "link_staff", "curator")
    token = _bearer(curator)
    begun = await async_client.post(
        "/api/auth/oauth/gene-curator/link", headers=token, json={"next": "/profile"}
    )
    assert begun.status_code == 200, begun.text
    url = begun.json()["authorization_url"]
    assert url.startswith("http://gc.local:8051/authorize?")
    assert token["Authorization"].split()[1] not in url
    cookie = begun.headers["set-cookie"].lower()
    assert cookie.startswith("kgdb_oauth_tx=") and "httponly" in cookie

    userinfo = {"sub": "gc-s", "email": "other.address@example.org"}
    location = await _callback(async_client, begun, userinfo)
    assert location.endswith("/profile?oauth_linked=gene_curator")
    assert _linked_to(db_session, "gc-s") == curator.id
    assert "oauth_code" in await sign_in(userinfo)


@pytest.mark.integration
async def test_link_needs_a_session_and_start_no_longer_takes_one(
    async_client: AsyncClient, db_session: Session
) -> None:
    curator = _user(db_session, "link_none", "curator")
    resp = await async_client.post("/api/auth/oauth/gene-curator/link", json={})
    assert resp.status_code == 401
    old = await async_client.get(
        "/api/auth/oauth/gene-curator/start",
        params={"mode": "link", "link_token": create_access_token(subject=curator.username)},
    )
    assert old.status_code == 400  # refused, not silently a login flow
    evil = await async_client.post(
        "/api/auth/oauth/gene-curator/link",
        headers=_bearer(curator),
        json={"next": "//evil.test"},
    )
    location = await _callback(async_client, evil, {"sub": "gc-n"})
    assert urlparse(location).path == "/profile"


@pytest.mark.integration
async def test_invitation_does_not_promote_an_unverified_gene_curator_account(
    sign_in: Callback, db_session: Session
) -> None:
    """Someone may have opened it under the invited expert's address."""
    assert "oauth_code" in await sign_in({"sub": "gc-squat", "email": "expert@example.org"})
    account = db_session.query(User).filter(User.email == "expert@example.org").one()
    invite = {"email": account.email, "full_name": "Dr. Expert", "role": "reviewer"}
    with pytest.raises(ResourceConflictError, match="unverified"):
        user_invites.create_or_update_invited_user(db_session, **invite)
    account.is_verified = True
    user, _, created = user_invites.create_or_update_invited_user(db_session, **invite)
    assert (user.role, created) == ("reviewer", False)
