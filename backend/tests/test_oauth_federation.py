"""Tests for KGDB <-> Gene Curator OAuth 2.1 + PKCE federation and admin provisioning."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.models.expert_review import UserIdentity
from app.models.user import User
from app.services.gene_curator_client import GeneCuratorProvisionResult


def _admin(db: Session, username: str = "fed_admin") -> User:
    u = User(
        email=f"{username}@example.org",
        username=username,
        hashed_password=get_password_hash("AdminPass!2026"),
        full_name="Federation Admin",
        role="admin",
        is_active=True,
        is_verified=True,
        is_admin=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _headers(user: User) -> dict[str, str]:
    tok = create_access_token(
        subject=user.username, role=user.role, permissions=user.get_permissions()
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest.mark.integration
async def test_providers_empty_when_unconfigured(async_client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "GENE_CURATOR_BASE_URL", None)
    monkeypatch.setattr(settings, "GENE_CURATOR_OAUTH_CLIENT_ID", None)
    resp = await async_client.get("/api/auth/oauth/providers")
    assert resp.status_code == 200
    assert resp.json() == {"providers": []}


@pytest.mark.integration
async def test_full_pkce_oauth_login_handoff_and_replay_protection(
    async_client, db_session: Session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "GENE_CURATOR_BASE_URL", "http://gc.local:8051")
    monkeypatch.setattr(settings, "GENE_CURATOR_PUBLIC_URL", "http://gc.local:8051")
    monkeypatch.setattr(settings, "GENE_CURATOR_OAUTH_CLIENT_ID", "kgdb-client-1")

    providers = (await async_client.get("/api/auth/oauth/providers")).json()["providers"]
    assert len(providers) == 1
    assert providers[0]["id"] == "gene_curator"

    start = await async_client.get(
        "/api/auth/oauth/gene-curator/start?next=/reviews",
        follow_redirects=False,
    )
    assert start.status_code == 302
    loc = urlparse(start.headers["location"])
    qs = parse_qs(loc.query)
    assert loc.path == "/authorize"
    assert qs["code_challenge_method"] == ["S256"]
    assert len(qs["code_challenge"][0]) == 43
    state = qs["state"][0]

    with (
        patch(
            "app.services.gene_curator_client.exchange_oauth_code",
            return_value={"access_token": "gc_pat_test_token"},
        ),
        patch(
            "app.services.gene_curator_client.fetch_userinfo",
            return_value={
                "sub": "gc-user-uuid-1234",
                "email": "dr.federated@example.org",
                "name": "Dr. Federated Expert",
                "orcid_id": "0000-0002-1825-0097",
                "institution": "Charite Berlin",
                "role": "user",
                "scopes": [{"scope_id": "s1", "scope_name": "kidney-genetics", "role": "reviewer"}],
            },
        ),
    ):
        cb = await async_client.get(
            f"/api/auth/oauth/gene-curator/callback?code=authcode123&state={state}",
            cookies=start.cookies,
            follow_redirects=False,
        )

    assert cb.status_code == 302
    cb_qs = parse_qs(urlparse(cb.headers["location"]).query)
    assert "oauth_code" in cb_qs
    assert "access_token" not in cb.headers["location"]
    handoff_code = cb_qs["oauth_code"][0]

    ex = await async_client.post("/api/auth/oauth/exchange", json={"code": handoff_code})
    assert ex.status_code == 200, ex.text
    tokens = ex.json()
    assert tokens["access_token"]
    assert "refresh_token" in ex.cookies

    replay = await async_client.post("/api/auth/oauth/exchange", json={"code": handoff_code})
    assert replay.status_code == 401

    me = (
        await async_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
    ).json()
    assert me["email"] == "dr.federated@example.org"
    assert me["role"] == "reviewer"
    assert me["orcid"] == "0000-0002-1825-0097"

    identities = (
        await async_client.get(
            "/api/auth/oauth/identities",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
    ).json()
    assert len(identities) == 1
    assert identities[0]["provider"] == "gene_curator"
    assert identities[0]["subject"] == "gc-user-uuid-1234"


@pytest.mark.integration
async def test_admin_invite_and_existing_user_gene_curator_provisioning(
    async_client, db_session: Session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    admin = _admin(db_session)

    with patch(
        "app.services.gene_curator_client.provision_scope_member",
        return_value=GeneCuratorProvisionResult(
            status="provisioned",
            gc_user_id="gc-uuid-new-999",
            created=True,
            setup_url="https://gc.example.org/setup-password?token=abc",
        ),
    ):
        resp = await async_client.post(
            "/api/admin/reviews/invite",
            headers=_headers(admin),
            json={
                "full_name": "Dr. Dual Account",
                "email": "dual.account@example.org",
                "orcid": "0000-0001-5109-3700",
                "affiliation": "University Hospital",
                "clinical_groups": ["cyst_cilio"],
                "provision_gene_curator": True,
                "gene_curator_role": "curator",
            },
        )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["gene_curator_status"] == "provisioned"
    assert data["gene_curator_user_id"] == "gc-uuid-new-999"
    assert data["gene_curator_setup_url"] == "https://gc.example.org/setup-password?token=abc"

    linked = (
        db_session.query(UserIdentity)
        .filter(
            UserIdentity.user_id == data["user_id"],
            UserIdentity.provider == "gene_curator",
        )
        .first()
    )
    assert linked is not None
    assert linked.subject == "gc-uuid-new-999"

    existing = User(
        email="existing.kgdb@example.org",
        username="existing_kgdb",
        hashed_password=get_password_hash("ExistingPass!2026"),
        full_name="Existing KGDB User",
        role="curator",
        is_active=True,
        is_verified=True,
    )
    db_session.add(existing)
    db_session.commit()
    db_session.refresh(existing)

    with patch(
        "app.services.gene_curator_client.provision_scope_member",
        return_value=GeneCuratorProvisionResult(
            status="linked_existing",
            gc_user_id="gc-uuid-existing-777",
            created=False,
        ),
    ):
        prov = await async_client.post(
            f"/api/admin/reviews/users/{existing.id}/provision-gene-curator",
            headers=_headers(admin),
            json={"role": "curator", "auto_accept": True},
        )
    assert prov.status_code == 200, prov.text
    # Gene Curator found that account by email or ORCID: its owner has to link it (no login yet)
    assert prov.json()["status"] == "link_required"
    assert "link it from their profile" in prov.json()["detail"]
    assert prov.json()["gc_user_id"] == "gc-uuid-existing-777"
    assert not db_session.query(UserIdentity).filter_by(user_id=existing.id).count()
