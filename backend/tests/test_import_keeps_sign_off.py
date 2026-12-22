"""A Gene Curator re-import ends a human sign-off only when the reviewed content changed, and
says so; a sign-off made while the import runs is never carried over to content nobody saw."""

import copy
import threading

import pytest

from app.models.expert_review import ReviewAssignment
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.user import User
from app.schemas.gene_disease_association import ReviewDecision
from app.services import expert_review_service as reviews
from app.services import gene_curator_import as gc
from app.services import gene_disease_association_service as workflow
from tests.fixtures.review_races import SYMBOLS, committed  # noqa: F401 - fixture
from tests.test_expert_review_rules import _make_reviewer
from tests.test_gene_curator_import import (  # noqa: F401 - fixtures
    AI_ROW,
    MENDELIAN,
    _events,
    _records,
    _row,
    admin,
    curator,
    genes,
)

pytestmark = pytest.mark.integration
EVIDENCE = copy.deepcopy(MENDELIAN["evidence"])
AI = _row(MENDELIAN, **AI_ROW, evidence={**EVIDENCE, "clinical_group": {"primary": "cakut"}})
RECURATED_ID = "11111111-0000-4000-8000-0000000000d2"


def _changed(**evidence) -> dict:
    return _row(AI, evidence={**AI["evidence"], **evidence})


def _sign(db, record: GDA, user: User) -> None:
    workflow.human_review(
        db, record.id, ReviewDecision(expected_updated_at=record.updated_at), user
    )


@pytest.mark.parametrize(
    "credit",
    [
        {"curator_name": "Renamed Curator"},
        {"reviewer_name": "Renamed Reviewer"},
        {"url": "https://gene-curator.example.org/moved/1"},
        {
            "contributions": [
                {"contributor": {"name": "agent-z", "agentType": "software"}, "activityType": {}}
            ]
        },
    ],
)
def test_changed_credit_or_link_keeps_the_sign_off(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
    credit,
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    _sign(db_session, record, curator)
    signed_at, published_at = record.human_reviewed_at, record.published_at
    report = gc.import_export(db_session, [_row(AI, **credit)], admin)
    assert report["replaced"] == report["sign_offs_reset"] == []
    [updated] = report["metadata_updated"]
    [field] = updated["changed_fields"]
    assert field in workflow.BOOKKEEPING_FIELDS
    assert (record.human_reviewed_at, record.human_reviewer_id) == (signed_at, curator.id)
    assert (record.status, record.published_at) == ("published", published_at)
    assert _events(db_session, record)[-1][0] == "gc_metadata"
    # stored: the same file again changes nothing
    again = gc.import_export(db_session, [_row(AI, **credit)], admin)
    assert again["metadata_updated"] == [] and len(again["already_imported"]) == 1


def test_changed_credit_keeps_an_open_review(db_session, genes, admin) -> None:  # noqa: F811
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    reviewer = _make_reviewer(db_session, "iks_rev", ["cakut"])
    reviews.pull_next_batch(db_session, reviewer)
    gc.import_export(db_session, [_row(AI, curator_name="Renamed Curator")], admin)
    assert record.review_state == "in_review"
    assert reviews.get_open_count(db_session, reviewer) == 1


def test_changed_content_resets_the_sign_off_and_reports_it(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    _sign(db_session, record, curator)
    signed_at = record.human_reviewed_at
    report = gc.import_export(
        db_session, [_changed(evidence_summary="Another reading of the evidence.")], admin
    )
    assert record.human_reviewed_at is None and record.human_reviewer_id is None
    [reset] = report["sign_offs_reset"]
    assert reset["record_id"] == record.id and reset["gene_symbol"] == "GC448A"
    assert reset["changed_fields"] == ["evidence_summary"]
    assert (reset["sign_off"], reset["signed_off_by"]) == ("human_review", curator.id)
    assert reset["signed_off_at"] == signed_at.isoformat()
    assert [r["record_id"] for r in report["replaced"]] == [record.id]
    # an unsigned record is replaced without being reported as a lost sign-off
    report = gc.import_export(db_session, [_changed(evidence_summary="Third reading.")], admin)
    assert len(report["replaced"]) == 1 and report["sign_offs_reset"] == []


def test_a_kgdb_publication_taken_back_is_reported(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
) -> None:
    gc.import_export(db_session, [MENDELIAN], admin)
    [record] = _records(db_session)
    workflow.submit(db_session, record.id, curator)
    seen = ReviewDecision(expected_updated_at=record.updated_at)
    workflow.publish(db_session, record.id, seen, curator)
    gc.import_export(db_session, [_row(MENDELIAN, curator_name="Renamed")], admin)
    assert record.status == "published"
    changed = _row(MENDELIAN, evidence={**EVIDENCE, "evidence_summary": "Rewritten."})
    [reset] = gc.import_export(db_session, [changed], admin)["sign_offs_reset"]
    assert (reset["sign_off"], reset["signed_off_by"]) == ("publication", curator.id)
    assert record.status == "draft"


def test_replacing_a_record_under_review_frees_the_reviewer(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    reviewer = _make_reviewer(db_session, "iks_rev", ["cakut"])
    reviews.pull_next_batch(db_session, reviewer)
    gc.import_export(db_session, [_changed(evidence_summary="New version.")], admin)
    assert record.review_state is None
    [assignment] = db_session.query(ReviewAssignment).filter_by(gene_id=record.gene_id)
    assert assignment.state == "withdrawn"
    # the new version is back in the pool, also for the same reviewer
    assert reviews.pull_next_batch(db_session, reviewer).gene_symbols == ["GC448A"]


@pytest.mark.parametrize("recurated", [False, True])
def test_a_sign_off_during_the_import_is_not_carried_to_the_new_version(
    committed,  # noqa: F811
    monkeypatch,
    recurated,
) -> None:
    """The reviewer signs off after the import read the record and before it writes."""
    row = _row(AI, approved_symbol=SYMBOLS[0], hgnc_id=committed.hgnc_ids[0])
    with committed.session() as db:
        gc.import_export(db, [row], db.get(User, committed.admin_id))
        record_id = db.query(GDA.id).filter(GDA.gene_id == committed.gene_ids[0]).scalar()

    changed = _row(row, evidence={**row["evidence"], "evidence_summary": "Not what was signed."})
    if recurated:  # a new Gene Curator curation of the same entity
        changed["curation_id"] = RECURATED_ID

    def sign() -> None:
        with committed.session() as db:
            _sign(db, db.get(GDA, record_id), db.get(User, committed.reviewer_ids[0]))

    real_values = gc._values

    def values(item, dropped):
        out = real_values(item, dropped)  # the record was read before (by curation id)
        thread = threading.Thread(target=sign)
        thread.start()
        thread.join(20)
        assert not thread.is_alive()
        return out

    if recurated:
        real_same = gc.same_entity

        class ReadThenSigned:
            def __init__(self, query):
                self.query = query

            def first(self):
                found = self.query.first()
                thread = threading.Thread(target=sign)
                thread.start()
                thread.join(20)
                assert not thread.is_alive()
                return found

        monkeypatch.setattr(gc, "same_entity", lambda q, r: ReadThenSigned(real_same(q, r)))
    else:
        monkeypatch.setattr(gc, "_values", values)

    with committed.session() as db:
        report = gc.import_export(db, [changed], db.get(User, committed.admin_id))
    with committed.session() as db:
        record = db.get(GDA, record_id)
        assert record.evidence_summary == "Not what was signed."
        assert (record.human_reviewed_at, record.human_reviewer_id) == (None, None)
    assert [r["signed_off_by"] for r in report["sign_offs_reset"]] == [committed.reviewer_ids[0]]
