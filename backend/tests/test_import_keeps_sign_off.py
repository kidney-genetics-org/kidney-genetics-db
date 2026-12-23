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
    ADOPTION,
    AI_ROW,
    MENDELIAN,
    SUSCEPTIBILITY,
    _bearer,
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
        {"approval_model": "model-y"},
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


def test_a_new_ai_reviewer_replaces_name_and_model_together(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    row = _row(AI, reviewer_name="Agent Y", approval_model="model-y")
    [updated] = gc.import_export(db_session, [row], admin)["metadata_updated"]
    assert updated["changed_fields"] == ["approval_model", "external_reviewer"]
    assert (record.external_reviewer, record.approval_model) == ("Agent Y", "model-y")


@pytest.mark.parametrize("curation_id", [AI["curation_id"], RECURATED_ID])
def test_an_export_without_evidence_never_replaces_a_record(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
    curation_id,
) -> None:
    """Gene Curator exports "evidence": null when the token lacks access to the scope."""
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    _sign(db_session, record, curator)
    before = workflow.to_response(record)
    row = _row(AI, evidence=None, curation_id=curation_id, curator_name="Renamed")
    report = gc.import_export(db_session, [row], admin)
    [rejected] = report["rejected"]
    assert rejected["record_id"] == record.id
    assert "evidence is null" in rejected["reason"] and "token" in rejected["reason"]
    assert not report["replaced"] + report["metadata_updated"] + report["sign_offs_reset"]
    db_session.refresh(record)
    assert workflow.to_response(record) == before


def test_an_export_without_evidence_updates_a_record_that_never_had_any(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
) -> None:
    """E.g. an adopted ClinGen classification, which has no evidence rows of its own."""
    bare = _row(MENDELIAN, **AI_ROW, adoption=ADOPTION, pmids=[], evidence=None)
    gc.import_export(db_session, [bare], admin)
    [record] = _records(db_session)
    assert record.evidence_strength == "Definitive"
    report = gc.import_export(db_session, [_row(bare, final_classification="moderate")], admin)
    assert report["rejected"] == [] and len(report["replaced"]) == 1
    assert record.evidence_strength == "Moderate"


def test_changed_content_keeps_a_methodology_version_the_export_lacks(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    version = record.methodology_version
    lacking = {"methodology": {**AI["methodology"], "version": None}}
    changed = _row(_changed(evidence_summary="New version."), **lacking)
    [replaced] = gc.import_export(db_session, [changed], admin)["replaced"]
    assert replaced["changed_fields"] == ["evidence_summary"]
    assert version is not None and record.methodology_version == version
    # another methodology: its version is unknown, not the old one
    other = {"methodology": {"schema_name": "Another SOP", "version": None}}
    gc.import_export(db_session, [_row(changed, **other)], admin)
    assert (record.methodology, record.methodology_version) == ("Another SOP", None)


def test_a_missing_methodology_version_is_not_a_change(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    version = record.methodology_version
    row = _row(AI, methodology={**AI["methodology"], "version": None})
    assert len(gc.import_export(db_session, [row], admin)["already_imported"]) == 1
    assert version is not None and record.methodology_version == version


def _form_payload(record: dict) -> dict:
    """What AssociationForm.vue sends when a curator opens a record and saves it unchanged
    (onSubmit and buildDiagnostics; stores/curation.ts removes the gene symbol)."""
    scores = record["scores"] or {}
    sent = {k: scores.get(k) for k in ("genetic", "experimental", "total")}
    if scores.get("association") is not None:  # the form has no field for it
        sent["association"] = scores["association"]
    diagnostics = record["diagnostics"]
    if diagnostics:
        diagnostics = {
            "recommended_transcript": diagnostics["recommended_transcript"],
            "detectability": diagnostics["detectability"],
            "detectability_note": diagnostics["detectability_note"],
            "resources": diagnostics["resources"],
        }
        diagnostics = diagnostics if any(diagnostics.values()) else None
    fields = (
        "disease_id disease_name evidence_strength citations evidence_summary relationship_type "
        "risk_allele odds_ratio odds_ratio_ci_low odds_ratio_ci_high moi methodology "
        "methodology_version source external_id external_url external_curator external_reviewer"
    ).split()
    return {k: record[k] for k in fields} | {
        "scores": sent if any(v is not None for v in sent.values()) else None,
        "diagnostics": diagnostics,
    }


@pytest.mark.parametrize("row", [AI, _row(SUSCEPTIBILITY, **AI_ROW)], ids=["mendelian", "allele"])
@pytest.mark.parametrize("saved_before", [False, True], ids=["imported", "older-row"])
async def test_saving_the_form_unchanged_keeps_the_sign_off(
    async_client,
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
    row,
    saved_before,
) -> None:
    gc.import_export(db_session, [row], admin)
    [record] = _records(db_session)
    reviewer = _make_reviewer(db_session, "iks_rev", ["cakut"])
    _sign(db_session, record, reviewer)
    seen = ReviewDecision(expected_updated_at=record.updated_at)
    workflow.return_to_draft(db_session, record.id, seen, reviewer)
    if saved_before:  # saves used to drop the nested keys the form does not send
        record.scores = {k: v for k, v in record.scores.items() if v is not None}
        if record.diagnostics:
            kept = {k: v for k, v in record.diagnostics.items() if v not in (None, [])}
            record.diagnostics = kept or None
        db_session.commit()
    headers = _bearer(curator)
    listed = await async_client.get("/api/curation/associations/workflow", headers=headers)
    [shown] = [r for r in listed.json()["data"] if r["id"] == record.id]
    url = f"/api/curation/associations/{record.id}"
    saved = await async_client.patch(url, json=_form_payload(shown), headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["human_reviewed_at"] is not None
    db_session.refresh(record)
    assert set(record.scores) == {"genetic", "experimental", "association", "total"}
    # a real change of a nested value still ends it
    payload = _form_payload(shown)
    payload["scores"]["total"] = 1.5
    saved = await async_client.patch(url, json=payload, headers=headers)
    assert saved.json()["human_reviewed_at"] is None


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


def test_changed_kind_of_approval_starts_the_review_over(db_session, genes, admin) -> None:  # noqa: F811
    human = {"approval_kind": "human", "approval_model": None}
    gc.import_export(db_session, [_row(AI, **human)], admin)
    report = gc.import_export(db_session, [AI], admin)
    assert [r["changed_fields"] for r in report["replaced"]] == [["approval_kind"]]


def test_changed_kind_of_approval_keeps_a_sign_off_made_here(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    _sign(db_session, record, curator)
    signed_at = record.human_reviewed_at
    human = _row(AI, approval_kind="human", approval_model=None)
    report = gc.import_export(db_session, [human], admin)
    assert report["replaced"] == report["sign_offs_reset"] == []
    assert _records(db_session) == [record]
    assert (record.status, record.human_reviewed_at) == ("published", signed_at)


HUMAN = _row(AI, approval_kind="human", approval_model=None)


def test_changed_kind_of_approval_does_not_republish_a_withdrawn_record(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    curator,  # noqa: F811
) -> None:
    gc.import_export(db_session, [HUMAN], admin)
    [record] = _records(db_session)
    workflow.submit(db_session, record.id, admin)
    for decide in (workflow.publish, workflow.return_to_draft):
        seen = ReviewDecision(expected_updated_at=record.updated_at)
        decide(db_session, record.id, seen, curator)
    report = gc.import_export(db_session, [AI], admin)
    assert report["replaced"] == []
    assert (record.status, record.reviewer_id) == ("draft", curator.id)


@pytest.mark.parametrize("objection", ["changes_requested", "under_discussion"])
def test_changed_kind_of_approval_keeps_an_open_objection(
    db_session,
    genes,  # noqa: F811
    admin,  # noqa: F811
    objection,
) -> None:
    gc.import_export(db_session, [AI], admin)
    [record] = _records(db_session)
    record.review_state = objection
    db_session.commit()
    assert gc.import_export(db_session, [HUMAN], admin)["replaced"] == []
    assert record.review_state == objection
