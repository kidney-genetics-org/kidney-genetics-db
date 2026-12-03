"""Privacy tests: scores & comments never leak publicly; credit gated by display_consent."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.security import create_access_token
from app.models.gene import Gene
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.user import User
from app.services import gene_curator_import as gc
from app.services.release_service import ReleaseService
from tests.fixtures.auth import get_or_create_user

FORBIDDEN_PUBLIC_KEYS = {
    "score",
    "review_score",
    "comment",
    "review_comment",
    "checks",
    "decision",
    "time_spent_seconds",
    "reviews",
}
ALL_CHECKS = {
    "entity": True,
    "evidence": True,
    "classification": True,
    "kidney_phenotype": True,
    "summary": True,
}


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


def _walk_keys(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k))
            found |= _walk_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            found |= _walk_keys(item)
    return found


def _seed_ai(db_session, symbol: str, hgnc_id: str, group: str) -> GDA:
    gene = Gene(approved_symbol=symbol, hgnc_id=hgnc_id)
    db_session.add(gene)
    db_session.flush()
    rec = GDA(
        gene_id=gene.id,
        disease_id="MONDO:0004691",
        disease_name="autosomal dominant polycystic kidney disease",
        relationship_type="mendelian",
        evidence_strength="Definitive",
        moi="HP:0000006",
        methodology="ClinGen Gene-Disease Validity SOP",
        methodology_version="12",
        source="gene_curator",
        external_id=f"gc-priv-{symbol}",
        external_url=f"https://gene-curator.org/curations/{symbol}",
        clinical_group={"primary": group, "secondary": [], "rationale": None},
        citations=["PMID:12345678"],
        evidence_summary=f"Summary for {symbol}.",
        status="published",
        curator_id=gc.import_account(db_session).id,
        published_at=datetime.now(UTC),
        approval_kind="ai",
        approval_model="claude-opus-test",
    )
    db_session.add(rec)
    db_session.flush()
    return rec


@pytest.mark.integration
async def test_public_endpoints_and_release_export_never_expose_scores_or_comments(
    async_client, db_session
) -> None:
    rec_rel = _seed_ai(db_session, "P0PRV1", "HGNC:999301", "complement")
    rec_dis = _seed_ai(db_session, "P0PRV2", "HGNC:999302", "complement")

    rev = get_or_create_user(db_session, "p0_priv_r", "p0_priv_r@example.org", "Pw-1!", "reviewer")
    rev.full_name = "Dr. Fake Privacy"
    rev.orcid = "0000-0002-1825-0097"
    rev.affiliation = "Private Check Hospital"
    rev.display_consent = True
    rev.clinical_groups = ["complement"]
    db_session.flush()

    assert (
        await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    ).status_code == 201
    db_session.refresh(rec_rel)
    db_session.refresh(rec_dis)

    assert (
        await async_client.post(
            f"/api/reviews/associations/{rec_rel.id}",
            json={
                "expected_updated_at": rec_rel.updated_at.isoformat(),
                "checks": ALL_CHECKS,
                "score": 9,
                "decision": "release",
                "comment": "SECRET_RELEASE_COMMENT_XYZ",
                "time_spent_seconds": 120,
            },
            headers=_bearer(rev),
        )
    ).status_code == 201

    assert (
        await async_client.post(
            f"/api/reviews/associations/{rec_dis.id}",
            json={
                "expected_updated_at": rec_dis.updated_at.isoformat(),
                "checks": {**ALL_CHECKS, "classification": False},
                "score": 3,
                "decision": "do_not_release",
                "comment": "SECRET_DISCUSS_COMMENT_XYZ",
                "time_spent_seconds": 240,
            },
            headers=_bearer(rev),
        )
    ).status_code == 201

    # 1. Public gene-filtered and list endpoints (anonymous)
    for params in ({"gene_symbol": "P0PRV1"}, {"gene_symbol": "P0PRV2"}, {"q": "P0PRV"}):
        resp = await async_client.get("/api/curation/associations/", params=params)
        assert resp.status_code == 200
        payload = resp.json()
        assert _walk_keys(payload) & FORBIDDEN_PUBLIC_KEYS == set()
        raw = json.dumps(payload)
        assert "SECRET_RELEASE_COMMENT_XYZ" not in raw
        assert "SECRET_DISCUSS_COMMENT_XYZ" not in raw

    # 2. Release export snapshot builder (keyed by gene_id)
    exported, _ = ReleaseService(db_session)._curated_by_gene(db_session)
    for rec in (rec_rel, rec_dis):
        assert rec.gene_id in exported
        assert _walk_keys(exported[rec.gene_id]) & FORBIDDEN_PUBLIC_KEYS == set()
        raw_exp = json.dumps(exported[rec.gene_id])
        assert "SECRET_RELEASE_COMMENT_XYZ" not in raw_exp
        assert "SECRET_DISCUSS_COMMENT_XYZ" not in raw_exp


@pytest.mark.integration
async def test_public_credit_shown_only_when_display_consent_is_true(
    async_client, db_session
) -> None:
    rec = _seed_ai(db_session, "P0CNS1", "HGNC:999303", "neoplasia")
    rev = get_or_create_user(db_session, "p0_cons_r", "p0_cons_r@example.org", "Pw-1!", "reviewer")
    rev.full_name = "Dr. Consent Tester"
    rev.orcid = "0000-0002-1694-233X"
    rev.affiliation = "Consent Clinic"
    rev.display_consent = False
    rev.clinical_groups = ["neoplasia"]
    db_session.flush()

    assert (
        await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    ).status_code == 201
    db_session.refresh(rec)
    assert (
        await async_client.post(
            f"/api/reviews/associations/{rec.id}",
            json={
                "expected_updated_at": rec.updated_at.isoformat(),
                "checks": ALL_CHECKS,
                "score": 10,
                "decision": "release",
            },
            headers=_bearer(rev),
        )
    ).status_code == 201

    # With display_consent = False: Human-reviewed date is present, identity fields are all None
    hidden = (
        await async_client.get("/api/curation/associations/", params={"gene_symbol": "P0CNS1"})
    ).json()["data"][0]
    assert hidden["human_reviewed_at"] is not None
    assert hidden["human_reviewer_name"] is None
    assert hidden["human_reviewer_orcid"] is None
    assert hidden["human_reviewer_affiliation"] is None

    # After opting into display_consent = True: name, ORCID, affiliation, date, and SOP version appear
    rev.display_consent = True
    db_session.flush()
    shown = (
        await async_client.get("/api/curation/associations/", params={"gene_symbol": "P0CNS1"})
    ).json()["data"][0]
    assert shown["human_reviewed_at"] is not None
    assert shown["human_reviewer_name"] == "Dr. Consent Tester"
    assert shown["human_reviewer_orcid"] == "0000-0002-1694-233X"
    assert shown["human_reviewer_affiliation"] == "Consent Clinic"
    assert shown["methodology_version"] == "12"
