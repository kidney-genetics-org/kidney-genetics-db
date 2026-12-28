"""Admin reviewer invitation flow and Gene Curator Phase 1 seam."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.exceptions import ResourceConflictError
from app.core.security import create_access_token
from app.models.user import User
from app.services import user_invites
from tests.fixtures.auth import get_or_create_user


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


@pytest.mark.integration
async def test_admin_invites_new_reviewer_sends_set_password_mail(
    async_client, db_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.org")
    sender = AsyncMock()
    monkeypatch.setattr("app.services.notifications.send_email", sender)
    from app.services.gene_curator_client import GeneCuratorProvisionResult

    seam: list[tuple[str, str]] = []

    def _fake_gc(_db, user, *, role="reviewer", auto_accept=True):
        seam.append((user.email, role))
        return GeneCuratorProvisionResult(status="linked_existing", gc_user_id="gc-1")

    monkeypatch.setattr(user_invites, "invite_to_gene_curator", _fake_gc)
    admin = get_or_create_user(db_session, "inv_adm", "inv_adm@example.org", "Pw-1!", "admin")

    resp = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Dr. Fake Cystic",
            "email": "fake.cystic@example.org",
            "orcid": "0000-0002-1825-0097",
            "affiliation": "Example Renal Institute",
            "clinical_groups": ["cyst_cilio"],
            "provision_gene_curator": True,
        },
        headers=_bearer(admin),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["role"] == "reviewer"
    assert body["orcid"] == "0000-0002-1825-0097"
    assert body["affiliation"] == "Example Renal Institute"
    assert body["clinical_groups"] == ["cyst_cilio"]
    assert body["created"] is True
    assert body["invite_url"] is None  # hidden when SMTP is enabled
    assert body["gene_curator_status"] == "linked_existing"
    assert sender.await_count == 1
    assert "/reset-password?token=" in sender.await_args.args[2]
    assert seam == [("fake.cystic@example.org", "reviewer")]


@pytest.mark.integration
async def test_invite_returns_url_without_smtp_and_rejects_bad_orcid_and_non_admin(
    async_client, db_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    admin = get_or_create_user(db_session, "inv_adm2", "inv_adm2@example.org", "Pw-1!", "admin")
    curator = get_or_create_user(db_session, "inv_cur", "inv_cur@example.org", "Pw-1!", "curator")

    forbidden = await async_client.post(
        "/api/admin/reviews/invite",
        json={"full_name": "X", "email": "x@example.org", "clinical_groups": ["cakut"]},
        headers=_bearer(curator),
    )
    assert forbidden.status_code == 403

    bad_orcid = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Bad Checksum",
            "email": "bad.orcid@example.org",
            "orcid": "0000-0002-1825-009X",
            "clinical_groups": ["cakut"],
        },
        headers=_bearer(admin),
    )
    assert bad_orcid.status_code in (400, 422)

    ok = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Dr. No Smtp",
            "email": "nosmtp.rev@example.org",
            "orcid": "0000-0002-1694-233X",
            "clinical_groups": ["cakut", "complement"],
        },
        headers=_bearer(admin),
    )
    assert ok.status_code == 201, ok.text
    assert "/reset-password?token=" in (ok.json()["invite_url"] or "")

    # Re-inviting existing reviewer merges clinical_groups without clobbering account
    again = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Dr. No Smtp",
            "email": "nosmtp.rev@example.org",
            "clinical_groups": ["neoplasia"],
        },
        headers=_bearer(admin),
    )
    assert again.status_code == 201, again.text
    assert again.json()["created"] is False
    assert set(again.json()["clinical_groups"]) == {"cakut", "complement", "neoplasia"}


@pytest.mark.integration
async def test_inviting_a_deactivated_user_says_so(async_client, db_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    admin = get_or_create_user(db_session, "inv_adm3", "inv_adm3@example.org", "Pw-1!", "admin")
    left = get_or_create_user(db_session, "inv_left", "inv_left@example.org", "Pw-1!", "viewer")
    left.is_active = False
    db_session.commit()

    resp = await async_client.post(
        "/api/admin/reviews/invite",
        json={"full_name": "X", "email": "INV_left@example.org", "clinical_groups": ["cakut"]},
        headers=_bearer(admin),
    )
    assert resp.status_code == 409
    assert "deactivated account" in resp.text
    db_session.refresh(left)
    assert (left.role, left.is_active) == ("viewer", False)


@pytest.mark.integration
async def test_resend_invite_replaces_the_link(async_client, db_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.org")
    sender = AsyncMock()
    monkeypatch.setattr("app.services.notifications.send_email", sender)
    admin = get_or_create_user(db_session, "re_adm", "re_adm@example.org", "Pw-1!", "admin")
    user = get_or_create_user(db_session, "re_rev", "re_rev@example.org", "Pw-1!", "reviewer")
    old_token = user_invites.renew_invite_token(user)
    db_session.commit()

    resp = await async_client.post(f"/api/auth/users/{user.id}/invite", headers=_bearer(admin))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"email": user.email, "invite_url": None}  # the link is only mailed
    assert sender.await_args.args[0] == user.email
    token = sender.await_args.args[2].split("token=")[1].split()[0]
    db_session.refresh(user)
    days_left = (user.password_reset_expires - datetime.now(UTC)).total_seconds() / 86400
    assert 6.9 < days_left <= user_invites.INVITE_VALID_DAYS

    async def _reset(value: str) -> int:
        body = {"token": value, "new_password": "New-Passw0rd!"}
        return (await async_client.post("/api/auth/reset-password", json=body)).status_code

    assert await _reset(old_token) == 400
    assert await _reset(token) == 200


@pytest.mark.integration
async def test_resend_invite_refusals_and_link_without_email(
    async_client, db_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    admin = get_or_create_user(db_session, "re_adm2", "re_adm2@example.org", "Pw-1!", "admin")
    user = get_or_create_user(db_session, "re_rev2", "re_rev2@example.org", "Pw-1!", "reviewer")

    async def _invite(user_id: int, by: User):
        return await async_client.post(f"/api/auth/users/{user_id}/invite", headers=_bearer(by))

    assert (await _invite(user.id, user)).status_code == 403
    assert (await _invite(999_999_999, admin)).status_code == 404
    assert (await _invite(admin.id, admin)).status_code == 409
    assert "/reset-password?token=" in (await _invite(user.id, admin)).json()["invite_url"]

    def _refuse(_db, _user) -> None:
        raise ResourceConflictError("User", "unproven")

    with monkeypatch.context() as patch:
        patch.setattr("app.api.endpoints.auth.refuse_unproven_account", _refuse)
        assert (await _invite(user.id, admin)).status_code == 409
    user.is_active = False
    db_session.commit()
    assert (await _invite(user.id, admin)).status_code == 409
