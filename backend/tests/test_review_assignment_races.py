"""Assignments that overlap in time: real threads and transactions on PostgreSQL."""

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.core.exceptions import ResourceConflictError
from app.models.expert_review import ReviewAssignment
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.user import User
from app.schemas.expert_review import AssignGenesRequest, ReviewChecks, SubmitReviewRequest
from app.schemas.gene_disease_association import ReviewDecision
from app.services import expert_review_service as reviews
from app.services import gene_disease_association_service as workflow
from tests.fixtures.review_races import GROUP, SYMBOLS, committed  # noqa: F401 - fixture
from tests.test_expert_review_rules import _seed_ai_record

pytestmark = pytest.mark.integration


@pytest.fixture
def race(committed):  # noqa: F811
    with committed.session() as db:
        for symbol, hgnc_id in zip(SYMBOLS, committed.hgnc_ids, strict=True):
            _seed_ai_record(db, symbol=symbol, hgnc_id=hgnc_id, clinical_group=GROUP)
        db.commit()
    return committed


def _together(*calls: Callable[[], object]) -> list[object]:
    """Run the calls in threads; each result is the return value or the exception."""
    results: list[object] = [None] * len(calls)

    def run(i: int) -> None:
        try:
            results[i] = calls[i]()
        except Exception as exc:
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive(), "deadlock"
    return results


def _pull(race, reviewer_id: int) -> list[str]:
    with race.session() as db:
        return reviews.pull_next_batch(db, db.get(User, reviewer_id)).gene_symbols


@pytest.fixture
def same_selection(monkeypatch):
    """Batches of two; hold each selection until another one is made too, so both see the same free genes."""
    barrier, real = threading.Barrier(2), reviews._select_batch_genes

    def select(*args, **kwargs):
        genes = real(*args, **{**kwargs, "limit": min(kwargs.get("limit", 2), 2)})
        try:
            barrier.wait(0.7)
        except threading.BrokenBarrierError:  # the other one waits its turn elsewhere
            pass
        return genes

    monkeypatch.setattr(reviews, "_select_batch_genes", select)


def test_two_reviewers_pulling_at_once_get_different_genes(race, same_selection) -> None:
    results = _together(*(lambda r=r: _pull(race, r) for r in race.reviewer_ids))
    assert all(isinstance(r, list) for r in results), results
    assert sorted(results[0] + results[1]) == sorted(SYMBOLS)


def test_a_double_click_on_pull_opens_one_batch(race, same_selection) -> None:
    reviewer = race.reviewer_ids[0]
    results = _together(*[lambda: _pull(race, reviewer)] * 2)
    assert sorted(type(r).__name__ for r in results) == ["ResourceConflictError", "list"], results


def test_a_gene_taken_in_another_transaction_is_a_conflict_not_a_server_error(race) -> None:
    """The unique index decides at the flush, before the commit."""
    now = datetime.now(UTC)
    rev1, rev2 = race.reviewer_ids

    def assign(call: Callable) -> object:
        with race.session() as other:
            other.add(
                ReviewAssignment(
                    batch_number=1,
                    clinical_group=GROUP,
                    reviewer_id=rev1,
                    gene_id=race.gene_ids[1],
                    due_at=now + timedelta(days=21),
                )
            )
            other.flush()
            results: list[object] = []
            thread = threading.Thread(target=lambda: results.extend(_together(call)))
            thread.start()
            time.sleep(1.5)  # it now waits for the uncommitted row
            other.commit()
            thread.join(30)
        with race.session() as db:
            assert db.query(ReviewAssignment).filter_by(reviewer_id=rev2).count() == 0
            assert db.query(GDA).filter(GDA.review_state.isnot(None)).count() == 0
            db.query(ReviewAssignment).filter_by(reviewer_id=rev1).delete()
            db.commit()
        return results[0]

    def explicit():
        payload = AssignGenesRequest(reviewer_id=rev2, gene_symbols=list(SYMBOLS[:2]))
        with race.session() as db:
            return reviews.admin_assign_genes(db, payload, db.get(User, race.admin_id))

    for call in (lambda: _pull(race, rev2), explicit):
        result = assign(call)
        assert isinstance(result, ResourceConflictError), repr(result)


def _submit(race, record_id: int, reviewer_id: int, decision: str):
    with race.session() as db:
        record = db.get(GDA, record_id)
        payload = SubmitReviewRequest(
            expected_updated_at=record.updated_at,
            checks=ReviewChecks(),
            score=9,
            decision=decision,
            comment="Seen.",
        )
        db.rollback()
        return reviews.submit_review(
            db, record_id, payload, db.get(User, reviewer_id)
        ).assignment_state


def test_last_two_records_decided_at_once_close_the_assignment(race) -> None:
    """One by the reviewer, one by a curator: whoever is second must see the other's decision."""
    reviewer = race.reviewer_ids[0]
    for round_ in range(5):
        with race.session() as db:
            for disease in (f"MONDO:000{round_}001", f"MONDO:000{round_}002"):
                _seed_ai_record(
                    db,
                    symbol=SYMBOLS[0],
                    hgnc_id=race.hgnc_ids[0],
                    disease_id=disease,
                    clinical_group=GROUP,
                )
            db.commit()
            payload = AssignGenesRequest(reviewer_id=reviewer, gene_symbols=[SYMBOLS[0]])
            reviews.admin_assign_genes(db, payload, db.get(User, race.admin_id))
            ids = [i for (i,) in db.query(GDA.id).filter(GDA.review_state == "in_review")]

        def confirm(ids=ids) -> str:
            with race.session() as db:
                admin = db.get(User, race.admin_id)
                for record_id in ids[1:]:
                    seen = ReviewDecision(expected_updated_at=db.get(GDA, record_id).updated_at)
                    workflow.human_review(db, record_id, seen, admin)
                return "confirmed"

        results = _together(lambda ids=ids: _submit(race, ids[0], reviewer, "release"), confirm)
        assert results[1] == "confirmed" and results[0] in ("assigned", "completed"), results
        with race.session() as db:
            open_ = db.query(ReviewAssignment).filter_by(gene_id=race.gene_ids[0], state="assigned")
            assert open_.count() == 0
