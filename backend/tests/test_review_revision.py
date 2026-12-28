"""An expert reviewer may change their own submitted review (#657)."""

import pytest
from sqlalchemy import text

from app.core.exceptions import ResourceConflictError
from app.core.exceptions import ValidationError as DomainValidationError
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.user import User
from app.schemas.expert_review import SubmitReviewRequest
from app.schemas.gene_disease_association import AssociationUpdate, ReviewDecision
from app.services import expert_review_service as service
from app.services import gene_curator_import as gc
from app.services import gene_disease_association_service as gda_service
from tests.fixtures.auth import get_or_create_user
from tests.test_expert_review_rules import ALL_CHECKS, _events, _make_reviewer, _seed_ai_record

pytestmark = pytest.mark.integration

DECISIONS = ("release", "release_minor_edits", "do_not_release")
GROUP = "nephrolithiasis"


@pytest.fixture
def reviewer(db_session) -> User:
    return _make_reviewer(db_session, "rev657_a", [GROUP])


@pytest.fixture
def other(db_session) -> User:
    return _make_reviewer(db_session, "rev657_b", [GROUP])


@pytest.fixture
def curator(db_session) -> User:
    return get_or_create_user(
        db_session, "rev657_cur", "rev657_cur@example.org", "Pw-1!", "curator"
    )


@pytest.fixture
def admin(db_session) -> User:
    return get_or_create_user(db_session, "rev657_adm", "rev657_adm@example.org", "Pw-1!", "admin")


def _seed(db, symbol: str = "REV657A", **kwargs):
    return _seed_ai_record(
        db, symbol=symbol, hgnc_id=f"HGNC:65{ord(symbol[-1])}", clinical_group=GROUP, **kwargs
    )[1]


def _submit(db, record, user, decision="release", **extra):
    db.refresh(record)
    body = {
        "expected_updated_at": record.updated_at,
        "checks": ALL_CHECKS,
        "score": 8,
        "decision": decision,
        "comment": f"{decision} comment",
        **extra,
    }
    return service.submit_review(db, record.id, SubmitReviewRequest(**body), user)


def _blocked(db, record, user) -> str | None:
    context = service.get_gene_context(db, record.gene.approved_symbol, user)
    return context.reviews_by_association[record.id].revision_blocked


def _seen(db, record) -> ReviewDecision:
    db.refresh(record)
    return ReviewDecision(expected_updated_at=record.updated_at)


@pytest.mark.parametrize("second", DECISIONS)
@pytest.mark.parametrize("first", DECISIONS)
def test_each_decision_can_be_revised(db_session, reviewer, first, second) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    old = _submit(db_session, record, reviewer, first)
    assert old.assignment_state == "completed"
    assert _blocked(db_session, record, reviewer) is None

    new = _submit(db_session, record, reviewer, second, score=9)

    assert new.id != old.id
    assert (new.assignment_id, new.assignment_state) == (old.assignment_id, "completed")
    released = second == "release"
    assert (record.human_reviewed_at is not None) == released
    assert record.human_reviewer_id == (reviewer.id if released else None)
    assert (gda_service.to_response(record)["human_reviewer_name"] is not None) == released
    assert record.review_state == service.REVIEW_OUTCOMES[second][0]
    stored = db_session.query(GdaReview).filter_by(association_id=record.id).order_by(GdaReview.id)
    assert [(r.decision, r.score) for r in stored] == [(first, 8), (second, 9)]
    assert _events(db_session, record.id)[-2:] == [
        service.REVIEW_OUTCOMES[first][1],
        "review_revise",
    ]
    # and again, now based on the revision
    _submit(db_session, record, reviewer, first)


def test_revision_keeps_the_submission_rules(db_session, reviewer) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    for bad in (
        {"decision": "release", "score": 6},
        {"decision": "do_not_release", "comment": " "},
        {"decision": "do_not_release", "score": None},
        {"decision": "outside_expertise"},
    ):
        with pytest.raises(DomainValidationError):
            _submit(db_session, record, reviewer, **bad)
    with pytest.raises(ResourceConflictError, match="changed since you loaded it"):
        _submit(db_session, record, reviewer, expected_updated_at=record.created_at)
    assert db_session.query(GdaReview).filter_by(association_id=record.id).count() == 1


def test_revising_one_record_leaves_the_other_and_the_assignment_alone(
    db_session, reviewer
) -> None:
    first = _seed(db_session)
    second = _seed(db_session, disease_id="MONDO:0005300", disease_name="chronic kidney disease")
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, first, reviewer)

    partly = _submit(db_session, first, reviewer, "do_not_release")

    assert partly.assignment_state == "assigned"
    db_session.refresh(second)
    assert second.review_state == "in_review"
    assert _submit(db_session, second, reviewer).assignment_state == "completed"
    signed_at, version = second.human_reviewed_at, second.updated_at
    _submit(db_session, first, reviewer, "release")
    db_session.refresh(second)
    assert (second.human_reviewed_at, second.updated_at) == (signed_at, version)


def test_earlier_batches_stay_reachable_and_do_not_block_the_next(db_session, reviewer) -> None:
    old = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, old, reviewer, "do_not_release")
    assert service.get_my_queue(db_session, reviewer).earlier_rows == []
    new = _seed(db_session, "REV657B")
    service.pull_next_batch(db_session, reviewer)

    _submit(db_session, old, reviewer)

    queue = service.get_my_queue(db_session, reviewer)
    assert [r.gene_symbol for r in queue.rows] == ["REV657B"]
    assert [r.gene_symbol for r in queue.earlier_rows] == ["REV657A"]
    assert queue.earlier_rows[0].associations[0].your_decision == "release"
    assert queue.open_genes == 1
    _submit(db_session, new, reviewer)
    _submit(db_session, old, reviewer, "do_not_release")
    _seed(db_session, "REV657C")
    assert service.pull_next_batch(db_session, reviewer).gene_symbols == ["REV657C"]


def test_a_partly_reviewed_gene_an_admin_took_back_stays_reachable(
    db_session, reviewer, other, admin
) -> None:
    record = _seed(db_session)
    _seed(db_session, disease_id="MONDO:0005300", disease_name="chronic kidney disease")
    service.pull_next_batch(db_session, reviewer)
    assignment_id = _submit(db_session, record, reviewer).assignment_id
    service.admin_release_assignment(
        db_session, assignment_id, service.ReleaseAssignmentRequest(), admin
    )
    queue = service.get_my_queue(db_session, reviewer)
    assert (queue.batch_number, [r.gene_symbol for r in queue.earlier_rows]) == (None, ["REV657A"])
    assert _blocked(db_session, record, reviewer) is None
    context = service.get_gene_context(db_session, "REV657A", reviewer)
    assert (context.assigned, context.batch_position, context.batch_total) == (False, None, None)
    assert _submit(db_session, record, reviewer, "do_not_release").assignment_state == "withdrawn"

    # The gene is in another reviewer's hands now
    service.pull_next_batch(db_session, other)
    assert "another reviewer" in _blocked(db_session, record, reviewer)
    with pytest.raises(ResourceConflictError, match="another reviewer"):
        _submit(db_session, record, reviewer)


def test_nobody_revises_the_review_of_someone_else(db_session, reviewer, other, admin) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    for user in (other, admin):
        with pytest.raises(ResourceConflictError):
            _submit(db_session, record, user, "do_not_release")
    db_session.refresh(record)
    assert record.human_reviewer_id == reviewer.id


@pytest.mark.parametrize("how", ["human_review", "publish"])
def test_a_curator_decision_ends_the_revision(db_session, reviewer, curator, how) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer, "do_not_release")
    if how == "human_review":
        gda_service.human_review(db_session, record.id, _seen(db_session, record), curator)
    else:
        gda_service.return_to_draft(db_session, record.id, _seen(db_session, record), curator)
        assert "published" in _blocked(db_session, record, reviewer)
        gda_service.submit(db_session, record.id, curator)
        gda_service.publish(db_session, record.id, _seen(db_session, record), curator)
    assert "a curator" in _blocked(db_session, record, reviewer)
    with pytest.raises(ResourceConflictError, match="a curator"):
        _submit(db_session, record, reviewer)


def _reimport(db, record, summary: str) -> None:
    """What the import does with a re-curation whose content differs."""
    gc._replace(
        record,
        {"evidence_summary": summary},
        {"kind": "ai", "model": "claude-opus-test"},
        gc.import_account(db),
    )
    gda_service._log(db, record, gc.REPLACE, None)
    db.commit()


def test_changed_content_ends_the_revision_even_if_it_is_changed_back(db_session, reviewer) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    before = record.evidence_summary
    _reimport(db_session, record, "Another summary")
    _reimport(db_session, record, before)
    assert "content" in _blocked(db_session, record, reviewer)
    with pytest.raises(ResourceConflictError, match="content"):
        _submit(db_session, record, reviewer)
    # It is assigned again like any other record: a new review, not a revision
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    assert _events(db_session, record.id)[-1] == "review_release"


def test_a_metadata_update_does_not_end_the_revision(db_session, reviewer) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    record.external_curator = "Someone"
    gda_service._log(db_session, record, gc.METADATA, None)
    db_session.commit()
    assert _blocked(db_session, record, reviewer) is None
    _submit(db_session, record, reviewer, "do_not_release")


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM gene_disease_association_events WHERE action = 'review_release'"
        " AND association_id = :id",
        "UPDATE gene_disease_associations SET evidence_summary = 'unlogged' WHERE id = :id",
    ],
)
def test_no_revision_without_proof_that_the_content_is_the_same(db_session, reviewer, sql) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    db_session.execute(text(sql), {"id": record.id})
    db_session.commit()
    with pytest.raises(ResourceConflictError, match="content"):
        _submit(db_session, record, reviewer)


def test_a_snapshot_from_before_a_column_existed_still_counts(db_session, reviewer) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    db_session.execute(
        text(
            "UPDATE gene_disease_association_events SET snapshot = snapshot - 'odds_ratio'"
            " WHERE association_id = :id"
        ),
        {"id": record.id},
    )
    db_session.commit()
    assert _blocked(db_session, record, reviewer) is None


def test_the_author_cannot_revise(db_session, reviewer, curator) -> None:
    record = _seed(db_session)
    service.pull_next_batch(db_session, reviewer)
    _submit(db_session, record, reviewer)
    gda_service.return_to_draft(db_session, record.id, _seen(db_session, record), curator)
    gda_service.update(
        db_session, record.id, AssociationUpdate(evidence_summary="Edited"), reviewer
    )
    with pytest.raises(ResourceConflictError):
        _submit(db_session, record, reviewer)
    assert db_session.query(ReviewAssignment).filter_by(reviewer_id=reviewer.id).count() == 1
