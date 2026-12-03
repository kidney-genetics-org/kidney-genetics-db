"""Migration 0031, ORCID ISO 7064 checksum, reviewer role, profile consent, and volunteer ORCID copy."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.orcid import validate_orcid
from app.core.security import create_access_token
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene import Gene
from app.models.gene_disease_association import GeneDiseaseAssociation
from app.models.user import User
from tests.fixtures.auth import get_or_create_user


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


def test_orcid_checksum_accepts_valid_and_x_and_rejects_bad_digit() -> None:
    assert validate_orcid(None) is None
    assert validate_orcid("  ") is None
    assert validate_orcid("0000-0002-1825-0097") == "0000-0002-1825-0097"
    assert validate_orcid("0000-0002-1694-233X") == "0000-0002-1694-233X"
    for bad in (
        "0000-0002-1825-009X",
        "0000-0002-1825-0098",
        "not-an-orcid",
        "0000-0002-1825-009",
    ):
        with pytest.raises(ValueError, match="ORCID"):
            validate_orcid(bad)


@pytest.mark.integration
async def test_reviewer_role_cannot_create_edit_or_publish_associations(
    async_client, db_session
) -> None:
    reviewer = get_or_create_user(
        db_session, "rev_p0_perm", "rev_p0_perm@example.org", "Pw-1!", "reviewer"
    )
    headers = _bearer(reviewer)
    assert (
        await async_client.get("/api/curation/associations/workflow", headers=headers)
    ).status_code == 403
    assert (
        await async_client.post(
            "/api/curation/associations/",
            json={
                "gene_symbol": "PKD1",
                "disease_id": "MONDO:0004691",
                "disease_name": "ADPKD",
                "evidence_strength": "Definitive",
                "citations": ["PMID:1"],
            },
            headers=headers,
        )
    ).status_code == 403
    assert (
        await async_client.patch(
            "/api/curation/associations/999999",
            json={"evidence_summary": "nope"},
            headers=headers,
        )
    ).status_code == 403
    for action in ("submit", "publish", "return-to-draft", "human-review"):
        resp = await async_client.post(
            f"/api/curation/associations/999999/{action}",
            json={"expected_updated_at": "2026-01-01T00:00:00+00:00"},
            headers=headers,
        )
        assert resp.status_code == 403, f"reviewer unexpectedly allowed on /{action}"


@pytest.mark.integration
async def test_patch_me_updates_only_consent_affiliation_orcid(async_client, db_session) -> None:
    reviewer = get_or_create_user(
        db_session, "rev_p0_me", "rev_p0_me@example.org", "Pw-1!", "reviewer"
    )
    headers = _bearer(reviewer)
    bad = await async_client.patch(
        "/api/auth/me", json={"orcid": "0000-0002-1825-009X"}, headers=headers
    )
    assert bad.status_code in (400, 422)

    # Attempting to escalate role via /me must be rejected
    escalate = await async_client.patch("/api/auth/me", json={"role": "admin"}, headers=headers)
    assert escalate.status_code in (400, 422)

    ok = await async_client.patch(
        "/api/auth/me",
        json={
            "display_consent": True,
            "affiliation": "Example University Hospital",
            "orcid": "0000-0002-1825-0097",
        },
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["display_consent"] is True
    assert body["affiliation"] == "Example University Hospital"
    assert body["orcid"] == "0000-0002-1825-0097"
    assert body["role"] == "reviewer"


@pytest.mark.integration
async def test_volunteer_approval_copies_orcid_and_affiliation(async_client, db_session) -> None:
    gene = Gene(approved_symbol="P0VOL1", hgnc_id="HGNC:999031")
    db_session.add(gene)
    db_session.flush()
    admin = get_or_create_user(db_session, "vol_p0_adm", "vol_p0_adm@example.org", "Pw-1!", "admin")

    bad_orcid = await async_client.post(
        "/api/volunteer-applications/",
        json={
            "gene_symbol": "P0VOL1",
            "name": "Bad Checksum",
            "email": "bad.vol@example.org",
            "orcid": "0000-0002-1825-009X",
            "motivation": "Testing bad checksum.",
        },
    )
    assert bad_orcid.status_code in (400, 422)

    apply_resp = await async_client.post(
        "/api/volunteer-applications/",
        json={
            "gene_symbol": "P0VOL1",
            "name": "Dr. Fake Volunteer",
            "email": "fake.vol.orcid@example.org",
            "affiliation": "Test Renal Center",
            "orcid": "0000-0002-1825-0097",
            "motivation": "Curating cystic genes.",
        },
    )
    assert apply_resp.status_code == 202
    apps = (await async_client.get("/api/volunteer-applications/", headers=_bearer(admin))).json()[
        "data"
    ]
    app_id = next(a["id"] for a in apps if a["email"] == "fake.vol.orcid@example.org")
    dec = await async_client.post(
        f"/api/volunteer-applications/{app_id}/decision",
        json={"decision": "approved", "role": "curator"},
        headers=_bearer(admin),
    )
    assert dec.status_code == 200, dec.text
    created = db_session.query(User).filter(User.email == "fake.vol.orcid@example.org").one()
    assert created.orcid == "0000-0002-1825-0097"
    assert created.affiliation == "Test Renal Center"


@pytest.mark.integration
def test_db_check_constraints_on_gda_reviews_and_assignments(db_session) -> None:
    gene = Gene(approved_symbol="P0CHK1", hgnc_id="HGNC:999032")
    db_session.add(gene)
    db_session.flush()
    r1 = get_or_create_user(db_session, "chk_r1", "chk_r1@example.org", "Pw-1!", "reviewer")
    r2 = get_or_create_user(db_session, "chk_r2", "chk_r2@example.org", "Pw-1!", "reviewer")
    db_session.execute(
        text(
            "INSERT INTO review_assignments"
            " (batch_number, clinical_group, reviewer_id, gene_id, state, due_at)"
            " VALUES (1, 'cyst_cilio', :r1, :g, 'assigned', now() + interval '21 days')"
        ),
        {"r1": r1.id, "g": gene.id},
    )
    db_session.flush()
    # Second simultaneous active assignment on same gene must fail uq_review_assignments_active_gene
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.execute(
                text(
                    "INSERT INTO review_assignments"
                    " (batch_number, clinical_group, reviewer_id, gene_id, state, due_at)"
                    " VALUES (1, 'cyst_cilio', :r2, :g, 'assigned', now() + interval '21 days')"
                ),
                {"r2": r2.id, "g": gene.id},
            )
    assert ReviewAssignment.__tablename__ == "review_assignments"
    assert GdaReview.__tablename__ == "gda_reviews"
    assert hasattr(GeneDiseaseAssociation, "review_state")
