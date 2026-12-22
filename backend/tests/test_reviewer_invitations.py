"""Admin reviewer invitation flow and Gene Curator Phase 1 seam."""

from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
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
