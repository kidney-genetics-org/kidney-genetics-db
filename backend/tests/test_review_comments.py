"""Tests for threaded, evidence-row-anchored internal review comments & privacy."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app.core.security import create_access_token, get_password_hash
from app.models.gene import Gene
from app.models.gene_disease_association import GeneDiseaseAssociation
from app.models.user import User
from app.services.release_service import ReleaseService


def _user(db: Session, username: str, role: str) -> User:
    u = User(
        email=f"{username}@example.org",
        username=username,
        hashed_password=get_password_hash("TestPass!2026"),
        full_name=f"Dr. {username.title()}",
        role=role,
        is_active=True,
        is_verified=True,
        is_admin=(role == "admin"),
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


def _assoc(
    db: Session, curator: User, symbol: str = "PKD1", disease: str = "MONDO:0004691"
) -> GeneDiseaseAssociation:
    gene = db.query(Gene).filter(Gene.approved_symbol == symbol).first()
    if gene is None:
        gene = Gene(approved_symbol=symbol, hgnc_id=f"HGNC:{abs(hash(symbol)) % 90000 + 1000}")
        db.add(gene)
        db.flush()
    assoc = GeneDiseaseAssociation(
        gene_id=gene.id,
        disease_id=disease,
        disease_name="Polycystic kidney disease",
        relationship_type="mendelian",
        clinical_group={"primary": "cyst_cilio", "secondary": [], "rationale": None},
        evidence_strength="Definitive",
        source="gene_curator",
        citations=["PMID:12345678"],
        evidence_summary="Summary for comment test.",
        status="published",
        approval_kind="ai",
        approval_model="claude-opus-4-6",
        external_id=f"11111111-2222-3333-4444-{abs(hash(symbol)) % 1000000000000:012d}",
        external_url=f"https://gene-curator.org/curations/{symbol}",
        curator_id=curator.id,
        published_at=datetime.now(UTC),
    )
    db.add(assoc)
    db.commit()
    db.refresh(assoc)
    return assoc


@pytest.mark.integration
async def test_comments_require_reviewer_curator_or_admin(
    async_client, db_session: Session
) -> None:
    curator = _user(db_session, "comm_curator", "curator")
    viewer = _user(db_session, "comm_viewer", "viewer")
    assoc = _assoc(db_session, curator, symbol="COMM_AUTHZ")

    assert (
        await async_client.get(f"/api/reviews/associations/{assoc.id}/comments")
    ).status_code == 401
    assert (
        await async_client.get(
            f"/api/reviews/associations/{assoc.id}/comments",
            headers=_headers(viewer),
        )
    ).status_code == 403
    assert (
        await async_client.post(
            f"/api/reviews/associations/{assoc.id}/comments",
            json={"body": "Viewer attempt"},
            headers=_headers(viewer),
        )
    ).status_code == 403


@pytest.mark.integration
async def test_threaded_anchored_comments_edit_resolve_and_privacy(
    async_client, db_session: Session
) -> None:
    reviewer = _user(db_session, "comm_rev", "reviewer")
    curator = _user(db_session, "comm_cur", "curator")
    assoc = _assoc(db_session, curator, symbol="COMM_THREAD")
    other_assoc = _assoc(db_session, curator, symbol="COMM_OTHER", disease="MONDO:0000002")

    with patch(
        "app.services.gene_curator_client.push_review_comment",
        return_value="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    ) as mock_push:
        root_resp = await async_client.post(
            f"/api/reviews/associations/{assoc.id}/comments",
            json={
                "anchor_path": "genetic.probands[0]",
                "body": "SECRET_COMMENT_CHECK_PMID_99999",
            },
            headers=_headers(reviewer),
        )
        assert root_resp.status_code == 201, root_resp.text
        root = root_resp.json()
        assert root["anchor_path"] == "genetic.probands[0]"
        assert root["status"] == "open"
        assert root["can_edit"] is True
        assert root["external_comment_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        mock_push.assert_called_once()

    reply_resp = await async_client.post(
        f"/api/reviews/associations/{assoc.id}/comments",
        json={"parent_id": root["id"], "body": "Confirmed PMID against ClinVar."},
        headers=_headers(curator),
    )
    assert reply_resp.status_code == 201, reply_resp.text
    reply = reply_resp.json()
    assert reply["parent_id"] == root["id"]
    assert reply["anchor_path"] == "genetic.probands[0]"

    bad_parent = await async_client.post(
        f"/api/reviews/associations/{other_assoc.id}/comments",
        json={"parent_id": root["id"], "body": "Cross-assoc"},
        headers=_headers(reviewer),
    )
    assert bad_parent.status_code == 422

    forbidden_edit = await async_client.patch(
        f"/api/reviews/comments/{root['id']}",
        json={"body": "Hijacked"},
        headers=_headers(curator),
    )
    assert forbidden_edit.status_code == 403

    resolve_resp = await async_client.patch(
        f"/api/reviews/comments/{root['id']}",
        json={"status": "resolved"},
        headers=_headers(curator),
    )
    assert resolve_resp.status_code == 200, resolve_resp.text
    assert resolve_resp.json()["status"] == "resolved"

    edit_resp = await async_client.patch(
        f"/api/reviews/comments/{root['id']}",
        json={"body": "SECRET_COMMENT_EDITED_99999"},
        headers=_headers(reviewer),
    )
    assert edit_resp.status_code == 200
    assert edit_resp.json()["body"] == "SECRET_COMMENT_EDITED_99999"

    pub_list = await async_client.get("/api/curation/associations/?gene_symbol=COMM_THREAD")
    assert pub_list.status_code == 200
    assert "SECRET_COMMENT" not in pub_list.text

    pub_search = await async_client.get("/api/curation/associations/?q=COMM_THREAD")
    assert pub_search.status_code == 200
    assert "SECRET_COMMENT" not in pub_search.text

    curated_by_gene, _ = ReleaseService(db_session)._curated_by_gene(db_session)
    assert "SECRET_COMMENT" not in str(curated_by_gene.get(assoc.gene_id, []))
