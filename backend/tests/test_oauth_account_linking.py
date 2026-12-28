"""Which KGDB account a Gene Curator sign-in may open, and how accounts get linked."""

import asyncio
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.endpoints import auth, oauth_federation
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.exceptions import ResourceConflictError
from app.core.security import create_access_token, get_password_hash, hash_reset_token
from app.main import app
from app.models.expert_review import UserIdentity
from app.models.user import RESERVED_USERNAMES, User
from app.services import gene_curator_client, user_invites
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
            "scopes": [{"scope_name": "kidney-genetics", "role": "admin"}],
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
        return_value=GeneCuratorProvisionResult(
            status="provisioned", gc_user_id="gc-inv", created=True
        ),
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
@pytest.mark.parametrize("role", ["viewer", "curator", "admin"])
async def test_provisioning_an_existing_account_does_not_let_it_sign_in(
    async_client: AsyncClient, sign_in: Callback, db_session: Session, role: str
) -> None:
    """Gene Curator picks an existing account by its self-declared ORCID or email."""
    admin = _user(db_session, "link_padm", "admin")
    target = _user(db_session, "link_ptarget", role)
    with patch(
        f"{CLIENT}.provision_scope_member",
        return_value=GeneCuratorProvisionResult(status="linked_existing", gc_user_id="gc-mallory"),
    ):
        resp = await async_client.post(
            f"/api/admin/reviews/users/{target.id}/provision-gene-curator",
            headers=_bearer(admin),
            json={"role": "reviewer"},
        )
    assert resp.json()["status"] == "link_required"
    assert "link it from their profile" in resp.json()["detail"]
    assert _linked_to(db_session, "gc-mallory") is None

    query = await sign_in({"sub": "gc-mallory", "email": target.email})
    assert "oauth_code" not in query


@pytest.mark.unit
@pytest.mark.parametrize(
    ("body", "created"),
    [
        ({"user_created": True}, True),
        ({"created": True}, True),
        ({"user_created": False, "created": True}, False),
        ({}, False),
    ],
)
def test_only_a_reported_creation_counts_as_a_new_account(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, bool], created: bool
) -> None:
    monkeypatch.setattr(settings, "GENE_CURATOR_SCOPE_ID", "scope")
    monkeypatch.setattr(settings, "GENE_CURATOR_SERVICE_TOKEN", SecretStr("t"))
    real_client = httpx.Client
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(201, json={"user_id": "gc-9", **body})
    )
    monkeypatch.setattr(
        gene_curator_client.httpx, "Client", lambda **_: real_client(transport=transport)
    )
    result = gene_curator_client.provision_scope_member(
        email="a@example.org", full_name=None, orcid=None, affiliation=None
    )
    assert (result.gc_user_id, result.created) == ("gc-9", created)


@pytest.mark.integration
async def test_verified_email_does_not_take_over_an_account_linked_to_someone_else(
    sign_in: Callback, db_session: Session
) -> None:
    viewer = _user(db_session, "link_taken", "viewer")
    assert "oauth_code" in await sign_in(
        {"sub": "gc-first", "email": viewer.email, "email_verified": True}
    )
    query = await sign_in({"sub": "gc-second", "email": viewer.email, "email_verified": True})
    assert "oauth_code" not in query
    assert _linked_to(db_session, "gc-second") is None


@pytest.mark.integration
async def test_an_account_opened_on_an_unverified_email_is_never_promoted(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    """Someone may hold it under the expert's address, with a session that outlives any fix."""
    admin = _user(db_session, "link_vadm", "admin")
    opened = await sign_in({"sub": "gc-squat", "email": "expert@example.org"})
    tokens = await async_client.post(
        "/api/auth/oauth/exchange", json={"code": opened["oauth_code"][0]}
    )
    squatter = {"Authorization": f"Bearer {tokens.json()['access_token']}"}
    account = db_session.query(User).filter(User.email == "expert@example.org").one()
    account_id = account.id
    invite = {"email": "expert@example.org", "full_name": "Dr. Expert", "role": "reviewer"}

    # Unlinking would remove the mark that the address is unproven
    unlinked = await async_client.delete(
        "/api/auth/oauth/identities/gene_curator", headers=squatter
    )
    assert unlinked.status_code == 409

    for change in ({"is_verified": True}, {"role": "reviewer"}, {"role": "admin"}):
        resp = await async_client.put(
            f"/api/auth/users/{account_id}", json=change, headers=_bearer(admin)
        )
        assert resp.status_code == 409, change
        assert "Delete that account" in resp.text
    with pytest.raises(ResourceConflictError, match="Delete that account"):
        user_invites.create_or_update_invited_user(db_session, **invite)
    db_session.refresh(account)
    assert (account.role, account.is_verified) == ("viewer", False)

    # The advice works: the new account belongs to whoever reads the invited address's mail
    deleted = await async_client.delete(f"/api/auth/users/{account_id}", headers=_bearer(admin))
    assert deleted.status_code == 200, deleted.text
    user, invite_token, created = user_invites.create_or_update_invited_user(db_session, **invite)
    assert (user.role, created) == ("reviewer", True)
    assert invite_token
    assert _linked_to(db_session, "gc-squat") is None


@pytest.mark.integration
async def test_other_unverified_accounts_can_be_verified_and_promoted(
    async_client: AsyncClient, db_session: Session
) -> None:
    """Only accounts that a sign-in opened are suspect, not every unverified linked one."""
    admin = _user(db_session, "link_oadm", "admin")
    for account in (_user(db_session, "link_ocur", "curator"), admin):
        account.is_verified = False
        db_session.add(
            UserIdentity(user_id=account.id, provider="gene_curator", subject=str(account.id))
        )
        db_session.commit()
        resp = await async_client.put(
            f"/api/auth/users/{account.id}", json={"is_verified": True}, headers=_bearer(admin)
        )
        assert resp.status_code == 200, resp.text

    own = _user(db_session, "link_oself", "viewer")
    own.is_verified = False
    db_session.commit()
    begun = await async_client.post(
        "/api/auth/oauth/gene-curator/link", headers=_bearer(own), json={}
    )
    await _callback(async_client, begun, {"sub": "gc-own", "email": own.email})
    assert _linked_to(db_session, "gc-own") == own.id
    resp = await async_client.put(
        f"/api/auth/users/{own.id}", json={"role": "reviewer"}, headers=_bearer(admin)
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.integration
async def test_the_mark_of_an_unproven_account_survives_sign_ins_and_relinking(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    admin = _user(db_session, "link_madm", "admin")
    await sign_in({"sub": "gc-mark", "email": "marked@example.org"})
    account = db_session.query(User).filter(User.email == "marked@example.org").one()

    async def link(sub: str) -> None:
        begun = await async_client.post(
            "/api/auth/oauth/gene-curator/link", headers=_bearer(account), json={}
        )
        await _callback(async_client, begun, {"sub": sub, "email": "marked@example.org"})
        assert _linked_to(db_session, sub) == account.id

    await sign_in({"sub": "gc-mark", "email": "marked@example.org", "email_verified": True})
    await link("gc-mark")
    await link("gc-mark-2")
    unlink = await async_client.delete(
        "/api/auth/oauth/identities/gene_curator", headers=_bearer(account)
    )
    assert unlink.status_code == 409
    resp = await async_client.put(
        f"/api/auth/users/{account.id}", json={"is_verified": True}, headers=_bearer(admin)
    )
    assert resp.status_code == 409


@pytest.mark.integration
async def test_the_right_person_can_link_after_the_account_was_separated_from_the_address(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    admin = _user(db_session, "link_sadm", "admin")
    claims = {"sub": "gc-sep", "email": "sep@example.org"}
    await sign_in(claims)
    account_id = _linked_to(db_session, "gc-sep")

    async def put(change: dict[str, Any]) -> None:
        resp = await async_client.put(
            f"/api/auth/users/{account_id}", json=change, headers=_bearer(admin)
        )
        assert resp.status_code == 200, resp.text

    # Deactivating alone keeps the subject: a blocked person gets no fresh account
    await put({"is_active": False})
    assert _linked_to(db_session, "gc-sep") == account_id
    assert "inactive" in (await sign_in({**claims, "email": "x@example.org"}))["oauth_error"][0]

    await put({"email": "separated@example.org"})
    assert _linked_to(db_session, "gc-sep") is None
    invited, _, created = user_invites.create_or_update_invited_user(
        db_session, email="sep@example.org", full_name="Dr. Sep", role="reviewer"
    )
    assert created
    begun = await async_client.post(
        "/api/auth/oauth/gene-curator/link", headers=_bearer(invited), json={}
    )
    await _callback(async_client, begun, claims)
    assert _linked_to(db_session, "gc-sep") == invited.id
    assert "oauth_code" in await sign_in(claims)

    # The old account stays suspect if someone reactivates it
    await put({"is_active": True})
    resp = await async_client.put(
        f"/api/auth/users/{account_id}", json={"role": "reviewer"}, headers=_bearer(admin)
    )
    assert resp.status_code == 409


@pytest.mark.integration
@pytest.mark.parametrize(
    ("changes", "released"),
    [
        ([{"email": "right@example.org"}, {"is_active": False}], False),
        (
            [{"email": "right@example.org"}, {"is_active": False, "email": "RIGHT@example.org"}],
            False,
        ),
        ([{"is_active": False, "email": "right@example.org"}], True),
        ([{"is_active": False}, {"email": "right@example.org"}], True),
    ],
    ids=["corrected-then-banned", "banned-with-email-resent", "one-request", "two-requests"],
)
async def test_only_changing_the_email_of_an_inactive_account_frees_the_subject(
    async_client: AsyncClient,
    sign_in: Callback,
    db_session: Session,
    changes: list[dict[str, Any]],
    released: bool,
) -> None:
    """A ban after an earlier email correction must not let the person open a fresh account."""
    admin = _user(db_session, "link_fadm", "admin")
    claims = {"sub": "gc-free", "email": "wrnog@example.org"}
    await sign_in(claims)
    account_id = _linked_to(db_session, "gc-free")
    for change in changes:
        resp = await async_client.put(
            f"/api/auth/users/{account_id}", json=change, headers=_bearer(admin)
        )
        assert resp.status_code == 200, resp.text

    assert _linked_to(db_session, "gc-free") == (None if released else account_id)
    if not released:
        assert "inactive" in (await sign_in(claims))["oauth_error"][0]
        assert _linked_to(db_session, "gc-free") == account_id


@pytest.mark.integration
@pytest.mark.parametrize("role", ["reviewer", "curator"])
async def test_an_unproven_account_with_a_role_is_not_invited(
    sign_in: Callback, db_session: Session, role: str
) -> None:
    """The invited person's name, ORCID and groups must not go to whoever opened it."""
    await sign_in(
        {
            "sub": "gc-held",
            "email": "held@example.org",
            "scopes": [{"scope_name": "kidney-genetics", "role": role}],
        }
    )
    account = db_session.query(User).filter(User.email == "held@example.org").one()
    assert account.role == role
    with pytest.raises(ResourceConflictError, match="Delete that account"):
        user_invites.create_or_update_invited_user(
            db_session, email="held@example.org", full_name="Dr. Expert", role="reviewer"
        )


@pytest.mark.integration
@pytest.mark.parametrize("state", ["inactive", "unproven"])
async def test_provisioning_is_refused_for_unusable_accounts(
    async_client: AsyncClient, sign_in: Callback, db_session: Session, state: str
) -> None:
    admin = _user(db_session, "link_pref", "admin")
    if state == "inactive":
        target = _user(db_session, "link_poff", "reviewer")
        target.is_active = False
        db_session.commit()
    else:
        await sign_in({"sub": "gc-unp", "email": "unproven@example.org"})
        target = db_session.query(User).filter(User.email == "unproven@example.org").one()
    with patch(f"{CLIENT}.provision_scope_member") as provision:
        resp = await async_client.post(
            f"/api/admin/reviews/users/{target.id}/provision-gene-curator",
            headers=_bearer(admin),
            json={"role": "reviewer"},
        )
    assert resp.status_code == 409, resp.text
    provision.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("scope_id", "scope", "role"),
    [
        (None, {"scope_id": "k", "scope_name": "kidney-genetics"}, "curator"),
        (None, {"scope_id": "c", "scope_name": "cardio"}, "viewer"),
        (None, {}, "viewer"),
        ("K", {"scope_id": "k", "scope_name": "renamed"}, "curator"),
        ("k", {"scope_id": "c", "scope_name": "kidney-genetics"}, "viewer"),
    ],
)
def test_only_roles_in_the_kidney_scope_count(
    monkeypatch: pytest.MonkeyPatch, scope_id: str | None, scope: dict[str, str], role: str
) -> None:
    monkeypatch.setattr(settings, "GENE_CURATOR_SCOPE_ID", scope_id)
    claims = {"role": "viewer", "scopes": [{**scope, "role": "curator"}]}
    assert oauth_federation._map_gc_role(claims) == role


@pytest.mark.unit
def test_a_login_code_works_once_even_for_simultaneous_requests() -> None:
    barrier = threading.Barrier(8)

    def use(_: int) -> bool:
        barrier.wait(5)
        return oauth_federation._use_handoff("same-code", time.time() + 60)

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(use, range(8))) == 1


@pytest.mark.integration
@pytest.mark.parametrize("name", sorted(RESERVED_USERNAMES))
def test_invited_accounts_never_get_a_reserved_username(db_session: Session, name: str) -> None:
    assert user_invites.unique_username(db_session, name) not in RESERVED_USERNAMES


@pytest.mark.unit
@pytest.mark.parametrize(
    ("env", "secure"), [("development", False), ("test", False), ("prod", True)]
)
def test_cookies_need_https_outside_development(
    monkeypatch: pytest.MonkeyPatch, env: str, secure: bool
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    assert settings.secure_cookies is secure


RESET = "reset-link-of-the-address"
NEW_PASSWORD = "Synthetic-Reset-1-Ok!"


def _mail_reset_link(db: Session, account: User) -> None:
    account.password_reset_token = hash_reset_token(RESET)
    account.password_reset_expires = datetime.now(UTC) + timedelta(hours=1)
    db.commit()


async def _reset_password(client: AsyncClient) -> Response:
    return await client.post(
        "/api/auth/reset-password", json={"token": RESET, "new_password": NEW_PASSWORD}
    )


@pytest.mark.integration
async def test_resetting_the_password_by_email_hands_the_account_to_the_address_owner(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    admin = _user(db_session, "link_hadm", "admin")
    claims = {
        "sub": "gc-squat2",
        "email": "owner@example.org",
        "name": "S. Quatter",
        "orcid_id": ORCID,
        "institution": "Elsewhere",
        "role": "admin",
    }
    opened = await sign_in(claims)
    tokens = await async_client.post(
        "/api/auth/oauth/exchange", json={"code": opened["oauth_code"][0]}
    )
    squatter = {"Authorization": f"Bearer {tokens.json()['access_token']}"}
    account = db_session.query(User).filter(User.email == "owner@example.org").one()

    # Everything the squatter can have open when the owner resets the password
    unused_code = (await sign_in(claims))["oauth_code"][0]
    begun_link = await async_client.post(
        "/api/auth/oauth/gene-curator/link", headers=squatter, json={}
    )
    link_cookie = begun_link.cookies["kgdb_oauth_tx"]

    _mail_reset_link(db_session, account)
    assert (await _reset_password(async_client)).status_code == 200

    async_client.cookies.set("kgdb_oauth_tx", link_cookie)
    back = await _callback(async_client, begun_link, {**claims, "sub": "gc-squat3"})
    assert "password+has+changed" in back
    async_client.cookies.clear()
    code = await async_client.post("/api/auth/oauth/exchange", json={"code": unused_code})
    assert code.status_code == 401
    assert (await async_client.get("/api/auth/me", headers=squatter)).status_code == 401
    assert "oauth_error" in await sign_in(claims)
    assert _linked_to(db_session, "gc-squat2") is None
    assert _linked_to(db_session, "gc-squat3") is None

    # The owner has an ordinary account now: they can sign in, link, and get a role
    login = await async_client.post(
        "/api/auth/login", data={"username": "owner@example.org", "password": NEW_PASSWORD}
    )
    owner = {"Authorization": f"Bearer {login.json()['access_token']}"}
    me = await async_client.get("/api/auth/me", headers=owner)
    profile = {k: me.json()[k] for k in ("role", "full_name", "orcid", "affiliation")}
    assert profile == {"role": "viewer", "full_name": None, "orcid": None, "affiliation": None}
    assert me.json()["is_verified"] is True
    begun = await async_client.post("/api/auth/oauth/gene-curator/link", headers=owner, json={})
    await _callback(async_client, begun, {"sub": "gc-owner", "email": "owner@example.org"})
    assert _linked_to(db_session, "gc-owner") == account.id
    resp = await async_client.put(
        f"/api/auth/users/{account.id}", json={"role": "reviewer"}, headers=_bearer(admin)
    )
    assert resp.status_code == 200, resp.text


@pytest.fixture
async def racing_client(test_engine: Any) -> AsyncGenerator[AsyncClient, None]:
    """Requests with a committed session each, so that they can race."""

    def own_session() -> Iterator[Session]:
        with SessionLocal() as db:
            yield db

    def clean() -> None:
        with SessionLocal() as db:
            db.query(User).filter(User.email == "raced@example.org").delete()
            db.commit()

    clean()
    app.dependency_overrides[get_db] = own_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
    clean()


@pytest.mark.integration
async def test_a_gene_curator_sign_in_during_the_reset_does_not_get_through(
    racing_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = {"sub": "gc-race", "email": "raced@example.org"}
    start = "/api/auth/oauth/gene-curator/start"
    await _callback(racing_client, await racing_client.get(start), claims)
    with SessionLocal() as db:
        _mail_reset_link(db, db.query(User).filter(User.email == "raced@example.org").one())

    hashing, go_on = threading.Event(), threading.Event()

    def slow_hash(password: str) -> str:
        hashing.set()
        assert go_on.wait(10)
        return get_password_hash(password)

    begun = await racing_client.get(start)
    monkeypatch.setattr(auth, "get_password_hash", slow_hash)
    reset = asyncio.create_task(_reset_password(racing_client))
    assert await asyncio.to_thread(hashing.wait, 10)
    squatter = asyncio.create_task(_callback(racing_client, begun, claims))
    await asyncio.sleep(0.5)  # the sign-in has read the account and waits for the reset
    assert not squatter.done()
    go_on.set()
    assert (await reset).status_code == 200
    assert "oauth_error" in await squatter


@pytest.mark.integration
async def test_a_blocked_person_cannot_free_their_identity_with_a_reset(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    claims = {"sub": "gc-blocked", "email": "blocked@example.org"}
    await sign_in(claims)
    account = db_session.query(User).filter(User.email == "blocked@example.org").one()
    account.is_active = False
    _mail_reset_link(db_session, account)
    await _reset_password(async_client)
    assert _linked_to(db_session, "gc-blocked") == account.id
    assert "inactive" in (await sign_in({**claims, "email": "x@example.org"}))["oauth_error"][0]


@pytest.mark.integration
async def test_the_reset_is_only_suggested_where_it_can_work(
    sign_in: Callback, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sign_in({"sub": "gc-hint", "email": "hint@example.org"})
    account = db_session.query(User).filter(User.email == "hint@example.org").one()

    def suggested() -> bool:
        with pytest.raises(ResourceConflictError) as refused:
            user_invites.refuse_unproven_account(db_session, account)
        return "reset its password" in str(refused.value)

    monkeypatch.setattr(settings, "SMTP_HOST", None)
    assert not suggested()
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.org")
    assert suggested()
    account.is_active = False
    assert not suggested()


@pytest.mark.integration
async def test_a_reset_keeps_the_links_of_an_ordinary_account(
    async_client: AsyncClient, db_session: Session
) -> None:
    user = _user(db_session, "link_keep", "reviewer")
    user.is_verified = False
    db_session.add(UserIdentity(user_id=user.id, provider="gene_curator", subject="gc-keep"))
    _mail_reset_link(db_session, user)
    assert (await _reset_password(async_client)).status_code == 200
    assert _linked_to(db_session, "gc-keep") == user.id
    db_session.refresh(user)
    assert user.is_verified is False


@pytest.mark.integration
async def test_a_reset_link_mailed_to_the_old_address_does_not_prove_the_new_one(
    async_client: AsyncClient, sign_in: Callback, db_session: Session
) -> None:
    admin = _user(db_session, "link_oadm", "admin")
    await sign_in({"sub": "gc-old", "email": "old@example.org"})
    account = db_session.query(User).filter(User.email == "old@example.org").one()
    _mail_reset_link(db_session, account)
    changed = await async_client.put(
        f"/api/auth/users/{account.id}", json={"email": "new@example.org"}, headers=_bearer(admin)
    )
    assert changed.status_code == 200
    assert (await _reset_password(async_client)).status_code == 400
    assert _linked_to(db_session, "gc-old") == account.id
