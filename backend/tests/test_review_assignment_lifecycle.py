"""Review assignments never outlive their review: every way out of it closes them, admins can
release or reassign them, and only people who may submit a review are given one."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import event

from app.core.exceptions import PermissionDeniedError
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.gene_disease_association import GeneDiseaseAssociationEvent as Event
from app.models.user import User
from app.schemas.gene_disease_association import AssociationUpdate, ReviewDecision
from app.services import expert_review_service as reviews
from app.services import gene_disease_association_service as workflow
from tests.fixtures.auth import get_or_create_user
from tests.test_expert_review_rules import (
    ALL_CHECKS,
    _bearer,
    _events,
    _make_reviewer,
    _seed_ai_record,
)

pytestmark = pytest.mark.integration
GROUP = "nephrolithiasis"


@pytest.fixture
def admin(db_session) -> User:
    return get_or_create_user(db_session, "ral_adm", "ral_adm@example.org", "Pw-1!", "admin")


@pytest.fixture
def curator(db_session) -> User:
    return get_or_create_user(db_session, "ral_cur", "ral_cur@example.org", "Pw-1!", "curator")


@pytest.fixture
def reviewer(db_session) -> User:
    return _make_reviewer(db_session, "ral_rev", [GROUP])


def _record(db_session, n: int, **kwargs) -> GDA:
    return _seed_ai_record(
        db_session, symbol=f"RAL{n}", hgnc_id=f"HGNC:99930{n}", clinical_group=GROUP, **kwargs
    )[1]


def _seen(record: GDA) -> ReviewDecision:
    return ReviewDecision(expected_updated_at=record.updated_at)


def _assignment(db_session, record: GDA) -> ReviewAssignment:
    return (
        db_session.query(ReviewAssignment)
        .filter(ReviewAssignment.gene_id == record.gene_id)
        .order_by(ReviewAssignment.id.desc())
        .first()
    )


def _review_body(record: GDA, decision: str = "release", **extra) -> dict:
    return {
        "expected_updated_at": record.updated_at.isoformat(),
        "checks": ALL_CHECKS,
        "score": 9,
        "decision": decision,
        **extra,
    }


def test_curator_confirmation_frees_the_reviewer(db_session, reviewer, curator) -> None:
    first, second = _record(db_session, 1), _record(db_session, 1, disease_id="MONDO:0000002")
    reviews.pull_next_batch(db_session, reviewer)
    workflow.human_review(db_session, first.id, _seen(first), curator)
    assert _assignment(db_session, first).state == "assigned"  # the gene's other record is open
    workflow.human_review(db_session, second.id, _seen(second), curator)
    closed = _assignment(db_session, first)
    assert (closed.state, closed.completed_at is not None) == ("withdrawn", True)
    # the reviewer is not blocked, and is not credited with a gene they did not review
    later = _record(db_session, 2)
    assert reviews.pull_next_batch(db_session, reviewer).gene_symbols == ["RAL2"]
    assert later.review_state == "in_review"
    assert [r.gene_symbol for r in reviews.get_my_queue(db_session, reviewer).rows] == ["RAL2"]
    assert reviews.get_gene_context(db_session, "RAL1", reviewer).assigned is False


async def test_partly_reviewed_gene_counts_as_completed(
    async_client, db_session, reviewer, curator
) -> None:
    first, second = _record(db_session, 1), _record(db_session, 1, disease_id="MONDO:0000002")
    reviews.pull_next_batch(db_session, reviewer)
    url = f"/api/reviews/associations/{first.id}"
    response = await async_client.post(url, json=_review_body(first), headers=_bearer(reviewer))
    assert response.json()["assignment_state"] == "assigned", response.text
    workflow.human_review(db_session, second.id, _seen(second), curator)
    assert _assignment(db_session, first).state == "completed"


def test_return_to_draft_ends_the_review_and_republishing_refills_the_pool(
    db_session, reviewer, curator
) -> None:
    record = _record(db_session, 1)
    second = get_or_create_user(db_session, "ral_c2", "ral_c2@example.org", "Pw-1!", "curator")
    reviews.pull_next_batch(db_session, reviewer)
    workflow.return_to_draft(db_session, record.id, _seen(record), curator)
    assert record.review_state is None
    assert _assignment(db_session, record).state == "withdrawn"
    workflow.submit(db_session, record.id, second)
    workflow.publish(db_session, record.id, _seen(record), curator)
    assert reviews.pull_next_batch(db_session, reviewer).gene_symbols == ["RAL1"]


def test_editing_reviewed_content_ends_the_sign_off_on_the_old_version(
    db_session, reviewer, curator
) -> None:
    record = _record(db_session, 1)
    second = get_or_create_user(db_session, "ral_c2", "ral_c2@example.org", "Pw-1!", "curator")
    workflow.human_review(db_session, record.id, _seen(record), reviewer)
    workflow.return_to_draft(db_session, record.id, _seen(record), second)
    same = AssociationUpdate(evidence_summary=record.evidence_summary, external_curator="B")
    workflow.update(db_session, record.id, same, curator)
    assert record.human_reviewer_id == reviewer.id  # only credit changed
    workflow.update(db_session, record.id, AssociationUpdate(evidence_summary="New"), curator)
    assert (record.human_reviewer_id, record.human_reviewed_at) == (None, None)


async def test_admin_lists_and_releases_an_assignment(
    async_client, db_session, admin, reviewer, curator
) -> None:
    record = _record(db_session, 1)
    reviews.pull_next_batch(db_session, reviewer)
    assignment = _assignment(db_session, record)
    assignment.due_at = datetime(2026, 1, 1, tzinfo=UTC)
    db_session.commit()
    base = "/api/admin/reviews/assignments"
    [row] = [
        r
        for r in (await async_client.get(base, headers=_bearer(admin))).json()
        if r["gene_symbol"] == "RAL1"
    ]
    assert row["assignment_id"] == assignment.id
    assert (row["reviewer_name"], row["reviewer_eligible"]) == (reviewer.full_name, True)
    assert row["overdue"] is True

    url = f"{base}/{assignment.id}/release"
    for user in (reviewer, curator):
        assert (await async_client.get(base, headers=_bearer(user))).status_code == 403
        assert (await async_client.post(url, headers=_bearer(user))).status_code == 403
    response = await async_client.post(url, headers=_bearer(admin))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "assignment_id": assignment.id,
        "gene_symbol": "RAL1",
        "previous_reviewer_id": reviewer.id,
        "previous_reviewer_name": reviewer.full_name,
        "released_associations": 1,
        "new_batch": None,
    }
    db_session.refresh(record)
    assert record.review_state is None
    assert _events(db_session, record.id) == ["review_assign", "review_withdraw"]
    assert (await async_client.post(url, headers=_bearer(admin))).status_code == 409
    missing = await async_client.post(f"{base}/999999999/release", headers=_bearer(admin))
    assert missing.status_code == 404
    # released, not declined: the same reviewer may take it again
    assert reviews.pull_next_batch(db_session, reviewer).gene_symbols == ["RAL1"]


async def test_admin_reassigns_an_assignment_or_changes_nothing(
    async_client, db_session, admin, reviewer
) -> None:
    record = _record(db_session, 1)
    other = _make_reviewer(db_session, "ral_other", [GROUP])
    viewer = get_or_create_user(db_session, "ral_v", "ral_v@example.org", "Pw-1!", "viewer")
    reviews.pull_next_batch(db_session, reviewer)
    old = _assignment(db_session, record)
    url = f"/api/admin/reviews/assignments/{old.id}/release"
    for target in (viewer.id, reviewer.id):
        bad = await async_client.post(url, json={"reassign_to": target}, headers=_bearer(admin))
        assert bad.status_code == 422, bad.text
        db_session.rollback()  # as closing the request's session does
        assert _assignment(db_session, record).id == old.id and old.state == "assigned"
    ok = await async_client.post(
        url, json={"reassign_to": other.id, "due_days": 7}, headers=_bearer(admin)
    )
    assert ok.status_code == 200, ok.text
    batch = ok.json()["new_batch"]
    assert (batch["reviewer_id"], batch["gene_symbols"]) == (other.id, ["RAL1"])
    db_session.refresh(record)
    assert record.review_state == "in_review" and old.state == "withdrawn"
    assert _assignment(db_session, record).reviewer_id == other.id
    assert _events(db_session, record.id) == ["review_assign", "review_withdraw", "review_assign"]
    done = await async_client.post(
        f"/api/reviews/associations/{record.id}", json=_review_body(record), headers=_bearer(other)
    )
    assert done.status_code == 201, done.text


@pytest.mark.parametrize(
    "change, reason",
    [({"is_active": False}, "is deactivated"), ({"role": "viewer"}, "has the role 'viewer'")],
)
def test_genes_of_a_former_reviewer_return_to_the_pool(
    db_session, admin, reviewer, change, reason
) -> None:
    record = _record(db_session, 1)
    other = _make_reviewer(db_session, "ral_other", [GROUP])
    reviews.pull_next_batch(db_session, reviewer)
    for key, value in change.items():
        setattr(reviewer, key, value)
    db_session.commit()

    def group():
        overview = reviews.get_admin_overview(db_session)
        return next(g for g in overview.groups if g.clinical_group == GROUP)

    assert (group().open_batches, group().unassigned_genes) == (0, 1)
    [row] = [r for r in reviews.list_open_assignments(db_session) if r.gene_symbol == "RAL1"]
    assert row.reviewer_eligible is False
    assert reviews.pull_next_batch(db_session, other).gene_symbols == ["RAL1"]
    assert (group().open_batches, group().unassigned_genes) == (1, 0)
    # a system action, not the other reviewer's
    freed = db_session.query(Event).filter_by(association_id=record.id, action="review_withdraw")
    assert (freed.one().user_id, freed.one().reason) == (None, f"reviewer {reviewer.id} {reason}")
    assert _events(db_session, record.id) == ["review_assign", "review_withdraw", "review_assign"]


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": "viewer"}])
async def test_an_admin_edit_frees_the_genes_at_once(
    async_client, db_session, admin, reviewer, change
) -> None:
    record = _record(db_session, 1)
    reviews.pull_next_batch(db_session, reviewer)
    resp = await async_client.put(
        f"/api/auth/users/{reviewer.id}", json=change, headers=_bearer(admin)
    )
    assert resp.status_code == 200, resp.text
    db_session.refresh(record)
    assert record.review_state is None
    assert _events(db_session, record.id) == ["review_assign", "review_withdraw"]


async def test_whoever_is_assigned_can_use_the_queue_and_submit(
    async_client, db_session, admin
) -> None:
    """Assignment, queue, pull and submit accept the same roles (curators and admins included)."""
    for n, role in enumerate(reviews.REVIEWER_ROLES, start=1):
        user = get_or_create_user(db_session, f"ral_r{n}", f"ral_r{n}@example.org", "Pw-1!", role)
        user.clinical_groups = [GROUP]
        record = _record(db_session, n)
        db_session.commit()
        assigned = await async_client.post(
            "/api/admin/reviews/assign-genes",
            json={"reviewer_id": user.id, "gene_symbols": [f"RAL{n}"]},
            headers=_bearer(admin),
        )
        assert assigned.status_code == 201, (role, assigned.text)
        queue = await async_client.get("/api/reviews/my-queue", headers=_bearer(user))
        assert queue.status_code == 200 and queue.json()["open_genes"] == 1, role
        db_session.refresh(record)
        done = await async_client.post(
            f"/api/reviews/associations/{record.id}",
            json=_review_body(record),
            headers=_bearer(user),
        )
        assert done.status_code == 201, (role, done.text)
        # nothing left in the group: 409, not 403
        pull = await async_client.post("/api/reviews/batches/pull", headers=_bearer(user))
        assert pull.status_code == 409, (role, pull.text)
    viewer = get_or_create_user(db_session, "ral_v", "ral_v@example.org", "Pw-1!", "viewer")
    denied = await async_client.get("/api/reviews/my-queue", headers=_bearer(viewer))
    assert denied.status_code == 403


def test_nobody_is_assigned_a_curation_they_authored(db_session, admin, curator) -> None:
    """The author cannot review it, so it would be stuck with them."""
    own, foreign = _record(db_session, 1), _record(db_session, 2)
    own.curator_id = curator.id
    curator.clinical_groups = [GROUP]
    db_session.commit()
    payload = reviews.AssignGenesRequest(reviewer_id=curator.id, gene_symbols=["RAL1"])
    with pytest.raises(reviews.DomainValidationError, match="authored"):
        reviews.admin_assign_genes(db_session, payload, admin)
    assert reviews.pull_next_batch(db_session, curator).gene_symbols == ["RAL2"]
    assert foreign.review_state == "in_review"


def test_admin_overview_does_not_load_the_evidence(db_session, reviewer) -> None:
    record = _record(db_session, 1)
    record.evidence_data = {"rows": ["x" * 1000]}
    record.review_state = "under_discussion"
    db_session.add(
        GdaReview(
            association_id=record.id,
            reviewer_id=reviewer.id,
            reviewed_version_at=record.updated_at,
            checks=ALL_CHECKS,
            score=3,
            decision="do_not_release",
            comment="Discuss",
        )
    )
    db_session.commit()
    db_session.expire_all()
    statements: list[str] = []

    def capture(_conn, _cur, statement, *_):
        statements.append(statement)

    engine = db_session.get_bind().engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        overview = reviews.get_admin_overview(db_session)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    [item] = [i for i in overview.needs_attention if i.association_id == record.id]
    assert (item.gene_symbol, item.score, item.comment) == ("RAL1", 3, "Discuss")
    assert statements and not [s for s in statements if "evidence_data" in s]


def test_a_curator_may_return_an_import_and_then_edit_it(db_session, curator) -> None:
    record = _record(db_session, 1)
    workflow.return_to_draft(db_session, record.id, _seen(record), curator)
    workflow.update(db_session, record.id, AssociationUpdate(evidence_summary="New"), curator)
    assert (record.curator_id, record.reviewer_id) == (curator.id, None)


def test_reviewer_without_groups_cannot_pull_from_any(db_session) -> None:
    _record(db_session, 1)
    reviewer = _make_reviewer(db_session, "ral_none", [])
    with pytest.raises(PermissionDeniedError):
        reviews.pull_next_batch(db_session, reviewer, GROUP)
