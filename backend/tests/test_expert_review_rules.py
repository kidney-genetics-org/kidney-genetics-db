"""TDD tests for Phase 0 expert review rules, batching, transitions, and SysNDD hardening."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.core.security import create_access_token
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene import Gene
from app.models.gene_disease_association import (
    GeneDiseaseAssociation as GDA,
)
from app.models.gene_disease_association import (
    GeneDiseaseAssociationEvent as GDAEvent,
)
from app.models.user import User
from app.schemas.gene_disease_association import AssociationUpdate, ReviewDecision
from app.services import gene_curator_import as gc
from app.services import gene_disease_association_service as gda_service
from tests.fixtures.auth import get_or_create_user

ALL_CHECKS = {
    "entity": True,
    "lumping_splitting": True,
    "evidence": True,
    "classification": True,
    "kidney_phenotype": True,
    "summary": True,
}


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


def _seed_ai_record(
    db_session,
    *,
    symbol: str,
    hgnc_id: str,
    disease_id: str = "MONDO:0004691",
    disease_name: str = "autosomal dominant polycystic kidney disease",
    clinical_group: str = "cyst_cilio",
    strength: str = "Definitive",
    moi: str = "HP:0000006",
) -> tuple[Gene, GDA]:
    gene = db_session.query(Gene).filter(Gene.approved_symbol == symbol).first()
    if gene is None:
        gene = Gene(approved_symbol=symbol, hgnc_id=hgnc_id)
        db_session.add(gene)
        db_session.flush()
    importer = gc.import_account(db_session)
    now = datetime.now(UTC)
    rec = GDA(
        gene_id=gene.id,
        disease_id=disease_id,
        disease_name=disease_name,
        relationship_type="mendelian",
        evidence_strength=strength,
        moi=moi,
        methodology="ClinGen Gene-Disease Validity SOP",
        methodology_version="12",
        source="gene_curator",
        external_id=f"gc-{symbol}-{disease_id}-{moi}",
        external_url=f"https://gene-curator.org/curations/{symbol}",
        clinical_group={"primary": clinical_group, "secondary": [], "rationale": None},
        citations=["PMID:12345678"],
        evidence_summary=f"Summary for {symbol}.",
        status="published",
        curator_id=importer.id,
        published_at=now,
        approval_kind="ai",
        approval_model="claude-opus-test",
    )
    db_session.add(rec)
    db_session.flush()
    return gene, rec


def _make_reviewer(
    db_session,
    slug: str,
    groups: list[str],
    *,
    consent: bool = True,
    orcid: str = "0000-0002-1825-0097",
    affiliation: str = "Test Nephrology Center",
) -> User:
    user = get_or_create_user(db_session, slug, f"{slug}@example.org", "Pw-1!", "reviewer")
    user.full_name = f"Dr. {slug}"
    user.clinical_groups = groups
    user.display_consent = consent
    user.orcid = orcid
    user.affiliation = affiliation
    db_session.flush()
    return user


def _events(db_session, record_id: int) -> list[str]:
    rows = (
        db_session.query(GDAEvent.action)
        .filter(GDAEvent.association_id == record_id)
        .order_by(GDAEvent.id.asc())
        .all()
    )
    return [r[0] for r in rows]


@pytest.mark.integration
async def test_release_requires_score_at_least_7_and_writes_event(async_client, db_session) -> None:
    _, rec = _seed_ai_record(db_session, symbol="P0REL1", hgnc_id="HGNC:999101")
    rev = _make_reviewer(db_session, "p0_rel_rev", ["cyst_cilio"])
    pull = await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    assert pull.status_code == 201, pull.text
    db_session.refresh(rec)
    assert rec.review_state == "in_review"

    # Scores 0..6 cannot release
    for low_score in (0, 4, 6):
        bad = await async_client.post(
            f"/api/reviews/associations/{rec.id}",
            json={
                "expected_updated_at": rec.updated_at.isoformat(),
                "checks": ALL_CHECKS,
                "score": low_score,
                "decision": "release",
            },
            headers=_bearer(rev),
        )
        assert bad.status_code == 422, f"score {low_score} unexpectedly allowed release"

    # Score 7 succeeds and marks record Human-reviewed
    ok = await async_client.post(
        f"/api/reviews/associations/{rec.id}",
        json={
            "expected_updated_at": rec.updated_at.isoformat(),
            "checks": ALL_CHECKS,
            "score": 7,
            "decision": "release",
            "time_spent_seconds": 180,
        },
        headers=_bearer(rev),
    )
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["human_reviewed_at"] is not None
    assert body["review_state"] is None
    assert body["assignment_state"] == "completed"

    db_session.refresh(rec)
    assert rec.human_reviewer_id == rev.id
    assert rec.human_reviewed_at is not None
    assert rec.review_state is None
    assert _events(db_session, rec.id) == ["review_assign", "review_release"]


@pytest.mark.integration
async def test_non_release_decisions_require_comment_and_keep_record_visible(
    async_client, db_session
) -> None:
    _, rec_minor = _seed_ai_record(
        db_session, symbol="P0MIN1", hgnc_id="HGNC:999102", clinical_group="complement"
    )
    _, rec_disc = _seed_ai_record(
        db_session, symbol="P0DIS1", hgnc_id="HGNC:999103", clinical_group="complement"
    )
    rev = _make_reviewer(db_session, "p0_nonrel_rev", ["complement"])
    assert (
        await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    ).status_code == 201
    db_session.refresh(rec_minor)
    db_session.refresh(rec_disc)

    for rec, dec in (
        (rec_minor, "release_minor_edits"),
        (rec_disc, "do_not_release"),
        (rec_disc, "outside_expertise"),
    ):
        for empty_comment in (None, "", "   "):
            bad = await async_client.post(
                f"/api/reviews/associations/{rec.id}",
                json={
                    "expected_updated_at": rec.updated_at.isoformat(),
                    "checks": ALL_CHECKS,
                    "score": 5,
                    "decision": dec,
                    "comment": empty_comment,
                },
                headers=_bearer(rev),
            )
            assert bad.status_code == 422, f"{dec} accepted blank comment"

    minor_ok = await async_client.post(
        f"/api/reviews/associations/{rec_minor.id}",
        json={
            "expected_updated_at": rec_minor.updated_at.isoformat(),
            "checks": {**ALL_CHECKS, "summary": False},
            "score": 8,
            "decision": "release_minor_edits",
            "comment": "Fix typo in summary paragraph 2.",
        },
        headers=_bearer(rev),
    )
    assert minor_ok.status_code == 201, minor_ok.text
    assert minor_ok.json()["review_state"] == "changes_requested"
    assert minor_ok.json()["human_reviewed_at"] is None

    disc_ok = await async_client.post(
        f"/api/reviews/associations/{rec_disc.id}",
        json={
            "expected_updated_at": rec_disc.updated_at.isoformat(),
            "checks": {**ALL_CHECKS, "classification": False},
            "score": 3,
            "decision": "do_not_release",
            "comment": "Evidence points overcounted; needs board call.",
        },
        headers=_bearer(rev),
    )
    assert disc_ok.status_code == 201, disc_ok.text
    assert disc_ok.json()["review_state"] == "under_discussion"
    assert disc_ok.json()["human_reviewed_at"] is None

    # Record under expert discussion MUST stay visible on the public endpoint
    pub = await async_client.get("/api/curation/associations/", params={"gene_symbol": "P0DIS1"})
    assert pub.status_code == 200
    assert len(pub.json()["data"]) == 1
    assert pub.json()["data"][0]["review_state"] == "under_discussion"
    assert pub.json()["data"][0]["status"] == "published"

    assert _events(db_session, rec_minor.id) == ["review_assign", "review_minor_edits"]
    assert _events(db_session, rec_disc.id) == ["review_assign", "review_discuss"]


@pytest.mark.integration
async def test_stale_updated_at_rejected_with_409_and_writes_nothing(
    async_client, db_session
) -> None:
    _, rec = _seed_ai_record(
        db_session, symbol="P0STL1", hgnc_id="HGNC:999104", clinical_group="neoplasia"
    )
    rev = _make_reviewer(db_session, "p0_stale_rev", ["neoplasia"])
    assert (
        await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    ).status_code == 201
    db_session.refresh(rec)
    stale_ts = (rec.updated_at - timedelta(seconds=5)).isoformat()

    resp = await async_client.post(
        f"/api/reviews/associations/{rec.id}",
        json={
            "expected_updated_at": stale_ts,
            "checks": ALL_CHECKS,
            "score": 9,
            "decision": "release",
        },
        headers=_bearer(rev),
    )
    assert resp.status_code == 409
    assert db_session.query(GdaReview).filter(GdaReview.association_id == rec.id).count() == 0
    db_session.refresh(rec)
    assert rec.review_state == "in_review"
    assert rec.human_reviewed_at is None


@pytest.mark.integration
async def test_batch_takes_10_genes_with_all_associations_and_blocks_second_pull(
    async_client, db_session
) -> None:
    # Seed 12 genes in nephrolithiasis; gene 01 has TWO associations (kept together in one batch)
    for i in range(1, 13):
        _seed_ai_record(
            db_session,
            symbol=f"P0BAT{i:02d}",
            hgnc_id=f"HGNC:9992{i:02d}",
            clinical_group="nephrolithiasis",
        )
    _, risk = _seed_ai_record(
        db_session,
        symbol="P0BAT01",
        hgnc_id="HGNC:999201",
        disease_id="MONDO:0005308",
        disease_name="ciliopathy",
        clinical_group="nephrolithiasis",
        strength="Limited",
        moi="HP:0000007",
    )
    risk.relationship_type = "susceptibility"
    risk.evidence_strength = "Established association"
    risk.risk_allele = "CFH-H3 haplotype"
    rev = _make_reviewer(db_session, "p0_batch_rev", ["nephrolithiasis"])

    pull = await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    assert pull.status_code == 201, pull.text
    body = pull.json()
    assert body["batch_number"] == 1
    assert body["assigned_count"] == 10

    # Pulling again while batch 1 is open must fail with 409
    pull2 = await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    assert pull2.status_code == 409

    # Check queue shows 10 genes and both associations for P0BAT01 together
    q = await async_client.get("/api/reviews/my-queue", headers=_bearer(rev))
    assert q.status_code == 200
    qbody = q.json()
    assert qbody["total_genes"] == 10
    assert qbody["open_genes"] == 10
    assert qbody["can_pull_next"] is False
    bat01 = next(r for r in qbody["rows"] if r["gene_symbol"] == "P0BAT01")
    assert [(a["relationship_type"], a["risk_allele"]) for a in bat01["associations"]] == [
        ("mendelian", None),
        ("susceptibility", "CFH-H3 haplotype"),
    ]


@pytest.mark.integration
async def test_multi_association_gene_completion_and_partial_decline(
    async_client, db_session
) -> None:
    gene, rec1 = _seed_ai_record(
        db_session,
        symbol="P0MUL1",
        hgnc_id="HGNC:999110",
        disease_id="MONDO:0004691",
        clinical_group="tubulopathy",
        moi="HP:0000006",
    )
    _, rec2 = _seed_ai_record(
        db_session,
        symbol="P0MUL1",
        hgnc_id="HGNC:999110",
        disease_id="MONDO:0005308",
        disease_name="ciliopathy",
        clinical_group="tubulopathy",
        strength="Limited",
        moi="HP:0000007",
    )
    rev1 = _make_reviewer(db_session, "p0_mul_r1", ["tubulopathy"])
    rev2 = _make_reviewer(db_session, "p0_mul_r2", ["tubulopathy"])

    assert (
        await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev1))
    ).status_code == 201
    db_session.refresh(rec1)
    db_session.refresh(rec2)

    # Release association 1: gene assignment MUST stay 'assigned' while rec2 is still open
    r1_resp = await async_client.post(
        f"/api/reviews/associations/{rec1.id}",
        json={
            "expected_updated_at": rec1.updated_at.isoformat(),
            "checks": ALL_CHECKS,
            "score": 9,
            "decision": "release",
        },
        headers=_bearer(rev1),
    )
    assert r1_resp.status_code == 201
    assert r1_resp.json()["assignment_state"] == "assigned"

    # Decline association 2 as outside_expertise: rec1 stays Human-reviewed, rec2 returns to pool
    r2_resp = await async_client.post(
        f"/api/reviews/associations/{rec2.id}",
        json={
            "expected_updated_at": rec2.updated_at.isoformat(),
            "checks": ALL_CHECKS,
            "decision": "outside_expertise",
            "comment": "Ciliopathy entity is outside my tubulopathy focus.",
        },
        headers=_bearer(rev1),
    )
    assert r2_resp.status_code == 201
    assert r2_resp.json()["assignment_state"] == "declined"

    db_session.refresh(rec1)
    db_session.refresh(rec2)
    assert rec1.human_reviewed_at is not None and rec1.review_state is None
    assert rec2.human_reviewed_at is None and rec2.review_state is None

    # rev1 cannot immediately re-pull the declined gene, while rev2 CAN pull it
    rev1_repull = await async_client.post(
        "/api/reviews/batches/pull", json={}, headers=_bearer(rev1)
    )
    assert rev1_repull.status_code == 409

    rev2_pull = await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev2))
    assert rev2_pull.status_code == 201
    assert gene.approved_symbol in rev2_pull.json()["gene_symbols"]


@pytest.mark.integration
async def test_admin_assign_least_loaded_and_unassigned_403(async_client, db_session) -> None:
    admin = get_or_create_user(db_session, "p0_adm_ll", "p0_adm_ll@example.org", "Pw-1!", "admin")
    # Group with no reviewers returns 409
    empty_group = await async_client.post(
        "/api/admin/reviews/groups/glomerulopathy/assign-next-batch",
        headers=_bearer(admin),
    )
    assert empty_group.status_code == 409

    rev_busy = _make_reviewer(db_session, "p0_ll_busy", ["glomerulopathy"])
    rev_idle = _make_reviewer(db_session, "p0_ll_idle", ["glomerulopathy"])

    # Seed 2 genes; assign 1 to rev_busy manually so rev_idle has fewer open genes
    g1, rec1 = _seed_ai_record(
        db_session, symbol="P0GLOM1", hgnc_id="HGNC:999121", clinical_group="glomerulopathy"
    )
    _, rec2 = _seed_ai_record(
        db_session, symbol="P0GLOM2", hgnc_id="HGNC:999122", clinical_group="glomerulopathy"
    )
    db_session.add(
        ReviewAssignment(
            batch_number=1,
            clinical_group="glomerulopathy",
            reviewer_id=rev_busy.id,
            gene_id=g1.id,
            state="assigned",
            due_at=datetime.now(UTC) + timedelta(days=21),
        )
    )
    rec1.review_state = "in_review"
    db_session.flush()

    # Unassigned reviewer cannot submit a review on rec1
    unassigned = await async_client.post(
        f"/api/reviews/associations/{rec1.id}",
        json={
            "expected_updated_at": rec1.updated_at.isoformat(),
            "checks": ALL_CHECKS,
            "score": 9,
            "decision": "release",
        },
        headers=_bearer(rev_idle),
    )
    assert unassigned.status_code == 403

    # Admin assign picks rev_idle (0 open genes < 1 open gene)
    assigned = await async_client.post(
        "/api/admin/reviews/groups/glomerulopathy/assign-next-batch",
        headers=_bearer(admin),
    )
    assert assigned.status_code == 201, assigned.text
    assert assigned.json()["reviewer_id"] == rev_idle.id
    assert assigned.json()["gene_symbols"] == ["P0GLOM2"]

    # Overview endpoint works for admin and is 403 for reviewer
    assert (
        await async_client.get("/api/admin/reviews/overview", headers=_bearer(rev_idle))
    ).status_code == 403
    ov = await async_client.get("/api/admin/reviews/overview", headers=_bearer(admin))
    assert ov.status_code == 200
    assert ov.json()["stats"]["open_batches"] >= 2
    assert any(g["clinical_group"] == "glomerulopathy" for g in ov.json()["groups"])


@pytest.mark.integration
async def test_sysndd_invariant_no_resave_raw_field_or_import_marks_human_reviewed(
    async_client, db_session
) -> None:
    curator = get_or_create_user(
        db_session, "p0_sys_c1", "p0_sys_c1@example.org", "Pw-1!", "curator"
    )
    curator2 = get_or_create_user(
        db_session, "p0_sys_c2", "p0_sys_c2@example.org", "Pw-1!", "curator"
    )
    _, rec = _seed_ai_record(
        db_session, symbol="P0SYS1", hgnc_id="HGNC:999130", clinical_group="cakut"
    )

    # 1. Raw approval/review fields on POST / PATCH are rejected (extra="forbid")
    raw_create = await async_client.post(
        "/api/curation/associations/",
        json={
            "gene_symbol": "P0SYS1",
            "disease_id": "MONDO:0005308",
            "disease_name": "ciliopathy",
            "evidence_strength": "Limited",
            "citations": ["PMID:1"],
            "human_reviewed_at": datetime.now(UTC).isoformat(),
        },
        headers=_bearer(curator),
    )
    assert raw_create.status_code in (400, 422)

    # 2. Returning an AI record to draft, editing, submitting, and publishing does NOT set human_reviewed_at
    gda_service.return_to_draft(
        db_session, rec.id, ReviewDecision(expected_updated_at=rec.updated_at), curator2
    )
    raw_patch = await async_client.patch(
        f"/api/curation/associations/{rec.id}",
        json={"human_reviewed_at": datetime.now(UTC).isoformat()},
        headers=_bearer(curator),
    )
    assert raw_patch.status_code in (400, 422)

    gda_service.update(
        db_session, rec.id, AssociationUpdate(evidence_summary="Edited draft."), curator
    )
    gda_service.submit(db_session, rec.id, curator)
    db_session.refresh(rec)
    gda_service.publish(
        db_session, rec.id, ReviewDecision(expected_updated_at=rec.updated_at), curator2
    )
    db_session.refresh(rec)
    assert rec.approval_kind == "ai"
    assert rec.human_reviewed_at is None
    assert rec.human_reviewer_id is None
    assert db_session.execute(text("SELECT 1")).scalar_one() == 1


@pytest.mark.integration
async def test_gene_context_returns_next_open_gene_in_batch_and_none_when_done(
    async_client, db_session
) -> None:
    recs = {}
    for idx, sym in enumerate(("P0NXT1", "P0NXT2", "P0NXT3"), start=1):
        _, rec = _seed_ai_record(
            db_session,
            symbol=sym,
            hgnc_id=f"HGNC:99914{idx}",
            clinical_group="cakut",
        )
        recs[sym] = rec

    rev = _make_reviewer(db_session, "p0_next_rev", ["cakut"])
    pull = await async_client.post("/api/reviews/batches/pull", json={}, headers=_bearer(rev))
    assert pull.status_code == 201, pull.text
    symbols = pull.json()["gene_symbols"]
    assert len(symbols) >= 3
    first, second, third = symbols[0], symbols[1], symbols[2]

    # First gene points to second; last gene wraps around to first
    ctx_first = await async_client.get(f"/api/reviews/genes/{first}", headers=_bearer(rev))
    assert ctx_first.status_code == 200
    assert ctx_first.json()["next_gene_symbol"] == second

    ctx_last = await async_client.get(f"/api/reviews/genes/{symbols[-1]}", headers=_bearer(rev))
    assert ctx_last.status_code == 200
    assert ctx_last.json()["next_gene_symbol"] == first

    # Complete every gene except the last one, then verify next_gene_symbol transitions to None
    for sym in symbols[:-1]:
        rec = recs[sym]
        db_session.refresh(rec)
        done = await async_client.post(
            f"/api/reviews/associations/{rec.id}",
            json={
                "expected_updated_at": rec.updated_at.isoformat(),
                "checks": ALL_CHECKS,
                "score": 9,
                "decision": "release",
            },
            headers=_bearer(rev),
        )
        assert done.status_code == 201, done.text

    # Completed first gene still points to the one remaining open gene
    ctx_after = await async_client.get(f"/api/reviews/genes/{first}", headers=_bearer(rev))
    assert ctx_after.status_code == 200
    assert ctx_after.json()["next_gene_symbol"] == symbols[-1]

    # The lone remaining open gene has no OTHER open gene -> None
    ctx_only = await async_client.get(f"/api/reviews/genes/{symbols[-1]}", headers=_bearer(rev))
    assert ctx_only.status_code == 200
    assert ctx_only.json()["next_gene_symbol"] is None

    # After completing the last gene as well, next_gene_symbol stays None
    last_rec = recs[symbols[-1]]
    db_session.refresh(last_rec)
    done_last = await async_client.post(
        f"/api/reviews/associations/{last_rec.id}",
        json={
            "expected_updated_at": last_rec.updated_at.isoformat(),
            "checks": ALL_CHECKS,
            "score": 10,
            "decision": "release",
        },
        headers=_bearer(rev),
    )
    assert done_last.status_code == 201, done_last.text

    ctx_done = await async_client.get(f"/api/reviews/genes/{third}", headers=_bearer(rev))
    assert ctx_done.status_code == 200
    assert ctx_done.json()["next_gene_symbol"] is None


@pytest.mark.integration
async def test_admin_assign_genes_supports_cross_group_batches_and_rejects_conflicts(
    async_client, db_session
) -> None:
    admin = get_or_create_user(
        db_session, "p0_cust_adm", "p0_cust_adm@example.org", "Pw-1!", "admin"
    )
    rev1 = _make_reviewer(db_session, "p0_cust_rev1", ["tubulopathy", "cyst_cilio"])
    rev2 = _make_reviewer(db_session, "p0_cust_rev2", ["cakut"])
    pub_user = get_or_create_user(
        db_session, "p0_cust_pub", "p0_cust_pub@example.org", "Pw-1!", "public"
    )

    _, rec_tub = _seed_ai_record(
        db_session, symbol="P0CST1", hgnc_id="HGNC:999151", clinical_group="tubulopathy"
    )
    _, rec_cys = _seed_ai_record(
        db_session, symbol="P0CST2", hgnc_id="HGNC:999152", clinical_group="cyst_cilio"
    )
    _, rec_cak = _seed_ai_record(
        db_session, symbol="P0CST3", hgnc_id="HGNC:999153", clinical_group="cakut"
    )

    # Non-admin rejected
    forbid = await async_client.post(
        "/api/admin/reviews/assign-genes",
        json={"reviewer_id": rev1.id, "gene_symbols": ["P0CST1"]},
        headers=_bearer(rev1),
    )
    assert forbid.status_code == 403

    # Public user cannot be assigned genes
    bad_role = await async_client.post(
        "/api/admin/reviews/assign-genes",
        json={"reviewer_id": pub_user.id, "gene_symbols": ["P0CST1"]},
        headers=_bearer(admin),
    )
    assert bad_role.status_code in (400, 422)

    # Unknown gene symbol rejected atomically (no partial assignment)
    bad_sym = await async_client.post(
        "/api/admin/reviews/assign-genes",
        json={"reviewer_id": rev1.id, "gene_symbols": ["P0CST1", "NO_SUCH_GENE"]},
        headers=_bearer(admin),
    )
    assert bad_sym.status_code in (400, 422)
    db_session.refresh(rec_tub)
    assert rec_tub.review_state is None

    # Cross-group custom assignment derives per-gene clinical_group and preserves order (deduplicating)
    ok = await async_client.post(
        "/api/admin/reviews/assign-genes",
        json={
            "reviewer_id": rev1.id,
            "gene_symbols": ["p0cst2", "P0CST1", "P0CST2"],
            "due_days": 14,
        },
        headers=_bearer(admin),
    )
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["reviewer_id"] == rev1.id
    assert body["clinical_group"] == "mixed"
    assert body["assigned_count"] == 2
    assert body["gene_symbols"] == ["P0CST2", "P0CST1"]

    db_session.refresh(rec_tub)
    db_session.refresh(rec_cys)
    assert rec_tub.review_state == "in_review"
    assert rec_cys.review_state == "in_review"

    # Appears in reviewer's queue in requested order
    queue = await async_client.get("/api/reviews/my-queue", headers=_bearer(rev1))
    assert queue.status_code == 200
    assert [r["gene_symbol"] for r in queue.json()["rows"]] == ["P0CST2", "P0CST1"]

    # Assigning an already-assigned gene fails atomically (P0CST3 must stay unassigned!)
    conflict = await async_client.post(
        "/api/admin/reviews/assign-genes",
        json={"reviewer_id": rev2.id, "gene_symbols": ["P0CST3", "P0CST1"]},
        headers=_bearer(admin),
    )
    assert conflict.status_code == 409
    db_session.refresh(rec_cak)
    assert rec_cak.review_state is None

    # Single-group assignment with explicit clinical_group override succeeds cleanly
    single = await async_client.post(
        "/api/admin/reviews/assign-genes",
        json={
            "reviewer_id": rev2.id,
            "gene_symbols": ["P0CST3"],
            "clinical_group": "cakut",
        },
        headers=_bearer(admin),
    )
    assert single.status_code == 201, single.text
    assert single.json()["clinical_group"] == "cakut"
    assert single.json()["gene_symbols"] == ["P0CST3"]
