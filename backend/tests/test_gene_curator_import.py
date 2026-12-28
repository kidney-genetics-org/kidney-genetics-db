"""One-shot Gene Curator export upload (#448), with a fixture in the pinned export v1 shape."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.security import create_access_token
from app.models.gene import Gene
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.gene_disease_association import GeneDiseaseAssociationEvent as Event
from app.models.user import User
from app.schemas.gene_disease_association import AssociationUpdate, ReviewDecision
from app.services import gene_curator_import as gc
from app.services import gene_disease_association_service as workflow
from tests.fixtures.auth import get_or_create_user

URL = "/api/admin/gene-curator/import"
PAGE = json.loads((Path(__file__).parent / "fixtures/gene_curator_export.json").read_text())
MENDELIAN, SUSCEPTIBILITY, PROBABLE, DIGENIC, NOT_IN_KGDB = PAGE["items"]


def _row(base: dict, **changes) -> dict:
    return {**copy.deepcopy(base), **changes}


def _page(*items: dict) -> dict:
    return {**PAGE, "items": list(items)}


def _file(doc) -> dict:
    content = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return {"file": ("export.json", content, "application/json")}


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


@pytest.fixture
def admin(db_session):
    return get_or_create_user(
        db_session, "gc448_admin", "gc448_admin@example.com", "Pw-1!", "admin"
    )


@pytest.fixture
def curator(db_session):
    return get_or_create_user(db_session, "gc448_cur", "gc448_cur@example.com", "Pw-1!", "curator")


@pytest.fixture
def genes(db_session):
    rows = [
        Gene(approved_symbol="GC448A", hgnc_id="HGNC:99944801"),
        Gene(approved_symbol="GC448B", hgnc_id="HGNC:99944802"),
    ]
    db_session.add_all(rows)
    db_session.commit()
    return rows


def _records(db_session) -> list[GDA]:
    return db_session.query(GDA).filter(GDA.source == "gene_curator").order_by(GDA.id).all()


def _events(db_session, record: GDA) -> list[tuple[str, int]]:
    rows = db_session.query(Event.action, Event.user_id).filter(Event.association_id == record.id)
    return [tuple(r) for r in rows.order_by(Event.id)]


def test_fixture_matches_pinned_schema_and_extra_fields_pass() -> None:
    assert len(gc.parse_export(json.dumps(PAGE).encode())) == 5
    added = _page(_row(MENDELIAN, field_added_in_v1={"x": 1}))
    assert len(gc.parse_export(json.dumps([added, _page()]).encode())) == 1


@pytest.mark.parametrize(
    "doc, error",
    [
        (_page(_row(MENDELIAN, total_score="16")), "$[0].items[0].total_score: matches no"),
        (
            _page({k: v for k, v in MENDELIAN.items() if k != "hgnc_id"}),
            "items[0].hgnc_id: required",
        ),
        (_page(_row(MENDELIAN, curation_id="not-a-uuid")), "curation_id: not a uuid"),
        (_page(_row(MENDELIAN, relationship_type="risk")), "relationship_type: must be one of"),
        ({**PAGE, "export_version": "2"}, "export_version: must be '1'"),
        ({"items": "x"}, "items: expected array"),
        (_page(_row(MENDELIAN, hgnc_id="HGNC:1\x00")), "hgnc_id: NUL is not allowed"),
    ],
)
def test_schema_mismatch_is_rejected(doc, error) -> None:
    with pytest.raises(gc.DomainValidationError) as e:
        gc.parse_export(json.dumps(doc).encode())
    assert "not a Gene Curator export v1" in e.value.message and error in e.value.message


@pytest.mark.integration
async def test_upload_is_admin_only_and_bad_files_are_4xx(
    async_client, db_session, admin, curator, monkeypatch
) -> None:
    assert (await async_client.post(URL, files=_file(PAGE))).status_code == 401
    assert (
        await async_client.post(URL, files=_file(PAGE), headers=_bearer(curator))
    ).status_code == 403
    for content in (
        b"not json",
        b"\xff\xfe",
        json.dumps(_page(_row(MENDELIAN, url=None))).encode(),
    ):
        resp = await async_client.post(URL, files=_file(content), headers=_bearer(admin))
        assert resp.status_code == 422, resp.text
    # Schema errors come as a list of paths, not only inside the message
    assert resp.json()["error"]["details"]["errors"] == ["$[0].items[0].url: expected string"]
    monkeypatch.setattr(gc, "MAX_UPLOAD", 10)
    resp = await async_client.post(URL, files=_file(PAGE), headers=_bearer(admin))
    assert resp.status_code == 422 and "larger than" in resp.json()["error"]["message"]
    assert _records(db_session) == []


@pytest.mark.integration
async def test_upload_creates_drafts_and_reupload_skips(
    async_client, db_session, genes, admin
) -> None:
    resp = await async_client.post(URL, files=_file(PAGE), headers=_bearer(admin))
    assert resp.status_code == 200, resp.text
    report = resp.json()
    # Mendelian and susceptibility on one gene, disease and MOI are two records (#472)
    assert [c["curation_id"] for c in report["created"]] == [
        MENDELIAN["curation_id"],
        SUSCEPTIBILITY["curation_id"],
    ]
    assert [g["hgnc_id"] for g in report["genes_not_in_kgdb"]] == ["HGNC:99944899"]
    assert len(report["rejected"]) == 2 and report["conflicts"] == []

    account = db_session.query(User).filter(User.username == "gene-curator-import").one()
    assert (account.is_active, account.role) == (False, "viewer")
    mendelian, susceptibility = _records(db_session)
    for record in (mendelian, susceptibility):
        assert (record.status, record.curator_id) == ("draft", account.id)
        assert _events(db_session, record) == [("gc_import", admin.id)]
    assert susceptibility.evidence_strength == "Established association"
    assert mendelian.evidence_strength == "Definitive"
    assert (mendelian.disease_id, mendelian.moi) == ("MONDO:0009633", "HP:0000007")
    assert (mendelian.external_id, mendelian.external_url) == (
        MENDELIAN["curation_id"],
        MENDELIAN["url"],
    )
    assert (mendelian.external_curator, mendelian.external_reviewer) == (
        "Alice Curator",
        "Bob Reviewer",
    )
    assert (mendelian.methodology, mendelian.methodology_version) == (
        "KGDB Mendelian Curation",
        "1",
    )
    assert mendelian.scores == {
        "genetic": 10.0,
        "experimental": 6.0,
        "association": None,
        "total": 16.0,
    }
    assert mendelian.citations[0] == "PMID:31000001" and len(mendelian.citations) == 14
    assert mendelian.evidence_summary.startswith("Ten unrelated")
    # Full structured curation evidence rows and score trace are preserved
    assert len(mendelian.evidence_data["genetic"]["probands"]) == 10
    assert len(mendelian.evidence_data["experimental"]["models"]) == 2
    assert len(mendelian.evidence_data["experimental"]["functional"]) == 2
    assert mendelian.evidence_data["replicated_over_time"] is True
    assert mendelian.evidence_data["score_trace"]["total_score"] == 16
    assert "diagnostics" not in mendelian.evidence_data
    assert len(susceptibility.evidence_data["association"]["studies"]) == 2

    # Re-upload: nothing changes, every imported curation is reported
    again = (await async_client.post(URL, files=_file([PAGE]), headers=_bearer(admin))).json()
    assert [a["record_id"] for a in again["already_imported"]] == [mendelian.id, susceptibility.id]
    assert again["created"] == [] and len(_records(db_session)) == 2
    assert _events(db_session, mendelian) == [("gc_import", admin.id)]


@pytest.mark.integration
def test_diagnostics_map_to_kgdb(db_session, genes, admin) -> None:
    report = gc.import_export(db_session, [MENDELIAN], admin)
    [record] = _records(db_session)
    d = record.diagnostics
    transcript = d["recommended_transcript"]
    assert (transcript["refseq"], transcript["mane_status"]) == ("NM_006580.4", "not_checked")
    assert transcript.get("verified_via") is None  # the agent's lookup trail is not public text
    assert d["detectability_note"] == "standard short-read testing adequate"
    [row] = d["detectability"]
    assert row["tools"] == [
        {
            "name": "ExomeDepth",
            "url": "https://github.com/vplagnol/ExomeDepth",
            "pmid_or_doi": "PMID:22942019",
        }
    ]
    [resource] = d["resources"]
    assert resource["verified"] == {"method": "fetched", "date": "2026-10-30"}
    assert resource["country_or_scope"] == "EU"
    [entry] = report["dropped_fields"]
    assert entry["fields"] == ["diagnostics_notes.transcript_verified_via"]


def test_detectability_source_objects_become_text() -> None:
    assert gc._source({"kind": "pmid", "id": "40263280"}) == "PMID:40263280"
    assert gc._source({"kind": "url", "id": "https://x.org"}) == "https://x.org"
    assert gc._source("PMID:1") == "PMID:1"


def test_working_notes_never_reach_public_text() -> None:
    dropped: list[str] = []
    note = (
        "Use sequencing plus CNV analysis. NBK1207 page itself showed a captcha to WebFetch; "
        "content verified via GeneFoundry GeneReviews API."
    )
    assert (
        gc.public_text(note, "detectability_note", dropped) == "Use sequencing plus CNV analysis."
    )
    assert gc.public_text("Checked with gnomad_get_gene_summary.", "x", dropped) is None
    assert gc.public_text("Fetched via the MCP server.", "x", []) is None
    kept = "Kidney failure at rest is rare. CD46 encodes membrane cofactor protein (MCP)."
    assert gc.public_text(kept, "evidence_summary", dropped) == kept
    assert dropped == ["detectability_note (working note)", "x (working note)"]


@pytest.mark.integration
def test_unknown_values_rejected(db_session, genes, admin) -> None:
    rows = [
        PROBABLE,
        DIGENIC,
        _row(
            MENDELIAN, curation_id="11111111-0000-4000-8000-0000000000aa", moi_hpo_id="HP:0000001"
        ),
        # A susceptibility tier is only valid for a susceptibility relationship
        _row(
            MENDELIAN,
            curation_id="11111111-0000-4000-8000-0000000000ab",
            final_classification="likely",
        ),
        _row(
            MENDELIAN,
            curation_id="11111111-0000-4000-8000-0000000000ac",
            status="archived",
            archive_reason="Curation deleted",
        ),
    ]
    report = gc.import_export(db_session, rows, admin)
    reasons = {r["curation_id"][-2:]: r["reason"] for r in report["rejected"]}
    assert "'probable' is not a mendelian class" in reasons["03"]
    assert "'Digenic' has no HPO term" in reasons["04"]
    assert "unknown MOI 'HP:0000001'" in reasons["aa"]
    assert "'likely' is not a mendelian class" in reasons["ab"]
    assert "archived" in reasons["ac"]
    assert _records(db_session) == []


@pytest.mark.integration
def test_existing_record_on_the_entity_is_a_conflict(db_session, genes, admin) -> None:
    kgdb = GDA(
        gene_id=genes[0].id,
        disease_id="MONDO:0009633",
        disease_name="x",
        evidence_strength="Strong",
        moi="HP:0000007",
        citations=["PMID:1"],
        curator_id=admin.id,
    )
    db_session.add(kgdb)
    db_session.commit()
    # A Gene Curator re-curation has a new curation_id; the KGDB key still decides
    recurated = _row(MENDELIAN, curation_id="11111111-0000-4000-8000-000000000011")
    report = gc.import_export(db_session, [MENDELIAN, recurated], admin)
    assert [(c["existing_record_id"], c["existing_source"]) for c in report["conflicts"]] == [
        (kgdb.id, "kgdb"),
        (kgdb.id, "kgdb"),
    ]
    assert report["created"] == [] and _records(db_session) == []


def _publish(db_session, record: GDA, user: User) -> None:
    db_session.refresh(record)
    seen = ReviewDecision(expected_updated_at=record.updated_at)
    workflow.publish(db_session, record.id, seen, user)


@pytest.mark.integration
def test_unedited_import_one_curator_submits_and_publishes(
    db_session, genes, admin, curator
) -> None:
    gc.import_export(db_session, [MENDELIAN], admin)
    [record] = _records(db_session)
    assert workflow.to_response(record)["imported_unclaimed"] is True
    workflow.submit(db_session, record.id, curator)
    _publish(db_session, record, curator)  # Gene Curator's review covers an unchanged import
    assert (record.status, record.reviewer_id) == ("published", curator.id)
    assert record.curator.username == "gene-curator-import"
    assert [a for a, _ in _events(db_session, record)] == ["gc_import", "submit", "publish"]


@pytest.mark.integration
def test_editing_an_import_takes_it_over(db_session, genes, admin, curator) -> None:
    second = get_or_create_user(db_session, "gc448_c2", "gc448_c2@example.com", "Pw-1!", "curator")
    gc.import_export(db_session, [MENDELIAN], admin)
    [record] = _records(db_session)
    workflow.update(db_session, record.id, AssociationUpdate(evidence_summary="Checked"), curator)
    assert record.curator_id == curator.id
    assert workflow.to_response(record)["imported_unclaimed"] is False
    with pytest.raises(workflow.PermissionDeniedError):  # now author-only
        workflow.submit(db_session, record.id, second)
    workflow.submit(db_session, record.id, curator)
    with pytest.raises(workflow.PermissionDeniedError):  # no self-review of the edit
        _publish(db_session, record, curator)
    _publish(db_session, record, second)
    assert (record.status, record.curator_id, record.reviewer_id) == (
        "published",
        curator.id,
        second.id,
    )


@pytest.mark.integration
def test_active_import_account_is_neither_author_nor_reused(db_session, genes, admin) -> None:
    gc.import_export(db_session, [MENDELIAN], admin)
    account = gc.import_account(db_session)
    account.is_active = True
    db_session.commit()
    [record] = _records(db_session)
    assert workflow.unclaimed_import(record) is False
    with pytest.raises(gc.ResourceConflictError):
        gc.import_export(db_session, [SUSCEPTIBILITY], admin)


@pytest.mark.integration
async def test_malformed_evidence_rejects_only_that_row(
    async_client, db_session, genes, admin
) -> None:
    evidence = MENDELIAN["evidence"]
    diagnostics = evidence["diagnostics"]
    detectability = diagnostics["detectability"][0]
    bad = {
        "a1": {**evidence, "diagnostics_notes": "x"},
        "a2": {**evidence, "diagnostics": ["x"]},
        "a3": {**evidence, "diagnostics": {**diagnostics, "recommended_transcript": "NM_1.1"}},
        "a4": {**evidence, "diagnostics": {**diagnostics, "detectability": ["x"]}},
        "a5": {**evidence, "diagnostics": {**diagnostics, "resources": [1]}},
        "a6": {
            **evidence,
            "diagnostics": {**diagnostics, "detectability": [{**detectability, "tools": "abc"}]},
        },
        "a7": {**evidence, "evidence_summary": 5},
    }
    rows = [
        _row(MENDELIAN, curation_id=f"11111111-0000-4000-8000-0000000000{k}", evidence=v)
        for k, v in bad.items()
    ]
    resp = await async_client.post(
        URL, files=_file(_page(*rows, SUSCEPTIBILITY)), headers=_bearer(admin)
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert [c["curation_id"] for c in report["created"]] == [SUSCEPTIBILITY["curation_id"]]
    assert sorted(r["curation_id"][-2:] for r in report["rejected"]) == sorted(bad)
    assert "tools must be a list" in str(report["rejected"])
    assert len(_records(db_session)) == 1


@pytest.mark.integration
def test_other_scope_rejected_and_curation_id_normalised(db_session, genes, admin) -> None:
    other = _row(SUSCEPTIBILITY, scope_name="other-scope")
    upper = _row(MENDELIAN, curation_id=MENDELIAN["curation_id"].upper())
    report = gc.import_export(db_session, [other, upper], admin)
    assert "scope 'other-scope' is not 'kidney-genetics'" in report["rejected"][0]["reason"]
    [record] = _records(db_session)
    assert record.external_id == MENDELIAN["curation_id"]
    assert gc.import_export(db_session, [MENDELIAN], admin)["already_imported"]


@pytest.mark.integration
def test_first_import_race_reuses_the_account(db_session, genes, admin, monkeypatch) -> None:
    """Another upload created the account between our lookup and our commit (deterministic)."""
    existing = gc.import_account(db_session)
    real_query, real_rollback = db_session.query, db_session.rollback
    misses, rollbacks = [], []

    def query(*entities):
        if entities[0] is User and not misses:  # the first lookup misses, once
            misses.append(entities)
            return SimpleNamespace(filter=lambda *_: SimpleNamespace(first=lambda: None))
        return real_query(*entities)

    def rollback():
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(db_session, "query", query)
    monkeypatch.setattr(db_session, "rollback", rollback)
    report = gc.import_export(db_session, [MENDELIAN], admin)
    monkeypatch.undo()

    assert misses and rollbacks == [1]  # the duplicate insert hit the unique key and rolled back
    assert [c["curation_id"] for c in report["created"]] == [MENDELIAN["curation_id"]]
    [record] = _records(db_session)
    assert record.curator_id == existing.id
    assert db_session.query(User).filter(User.username == "gene-curator-import").count() == 1


@pytest.mark.parametrize(
    "key, strength",
    [
        ("established", "Established association"),
        ("likely", "Likely association"),
        ("uncertain", "Uncertain association"),
        ("refuted", "Refuted association"),
    ],
)
def test_susceptibility_classes_map_to_kgdb_tiers(key, strength) -> None:
    values = gc._values(_row(SUSCEPTIBILITY, final_classification=key), [])
    assert (values["relationship_type"], values["evidence_strength"]) == (
        "susceptibility",
        strength,
    )


def test_values_keep_the_classification_when_only_diagnostics_fail() -> None:
    """GC does not check evidence-table cells: bad diagnostics are dropped, not the row."""
    evidence = copy.deepcopy(MENDELIAN["evidence"])
    evidence["diagnostics"]["resources"][0]["type"] = "patient_organization"  # US spelling
    dropped: list[str] = []
    values = gc._values(_row(MENDELIAN, evidence=evidence, mondo_id="MONDO_0009633"), dropped)
    assert (values["evidence_strength"], values["diagnostics"]) == ("Definitive", None)
    assert values["disease_id"] == "MONDO:0009633"
    assert any(d.startswith("diagnostics (diagnostics.resources.0.type") for d in dropped)
    with pytest.raises(ValueError, match="citations"):  # any other error still rejects
        gc._values(_row(MENDELIAN, evidence=evidence, pmids=[]), [])


def test_values_keep_susceptibility_association_points_and_flag_missing_evidence() -> None:
    row = _row(SUSCEPTIBILITY, scores={"association_total": 4, "total_score": 5}, evidence=None)
    dropped: list[str] = []
    values = gc._values(row, dropped)
    assert values["scores"]["association"] == 4
    assert dropped == ["evidence (null: export with a kidney-genetics member's token)"]


ADOPTION = {
    "type": "Statement",
    "id": "CGGV:assertion_x",
    "classification": "Definitive",
    "reportedIn": [{"title": "ClinGen KCCD", "urls": ["https://search.clinicalgenome.org/x"]}],
    "contributions": [
        {
            "contributor": {"name": "Kidney Cystic and Ciliopathy Disorders GCEP"},
            "activityType": {"name": "interpreter"},
            "date": "2023-10-25T00:00:00Z",
        }
    ],
}


@pytest.mark.integration
def test_adopted_clingen_imports_without_points_or_pmids(db_session, genes, admin) -> None:
    row = _row(
        MENDELIAN,
        adoption=ADOPTION,
        pmids=[],
        computed_verdict="no_known",
        curator_classification_rationale="ClinGen citation",
        genetic_score=0,
        experimental_score=0,
        total_score=0,
    )
    report = gc.import_export(db_session, [row], admin)
    assert report["rejected"] == []
    [record] = _records(db_session)
    assert (record.citations, record.scores) == ([], None)
    assert record.methodology == gc.ADOPTED and record.methodology_version is None
    assert record.adopted_clingen["expert_panel"].startswith("Kidney Cystic")
    assert record.adopted_clingen["classified_date"] == "2023-10-25"
    assert record.classification_rationale is None
    with pytest.raises(ValueError, match="malformed"):
        gc._values(_row(row, adoption={"id": "x"}), [])


def test_values_cite_clingen_beside_our_own_curation() -> None:
    row = _row(MENDELIAN, clingen_reference=ADOPTION, final_classification="definitive")
    values = gc._values(row, [])
    assert values["methodology"] != gc.ADOPTED and values["scores"] is not None
    assert values["adopted_clingen"]["classification"] == "Definitive"
    assert values["classification_rationale"] is None


def test_values_need_a_reason_to_differ_from_clingen() -> None:
    row = _row(
        MENDELIAN,
        clingen_reference=ADOPTION,
        final_classification="strong",
        computed_verdict="strong",
        curator_classification_rationale=None,
    )
    with pytest.raises(ValueError, match="differs from ClinGen"):
        gc._values(row, [])
    values = gc._values(_row(row, curator_classification_rationale="no replication"), [])
    assert values["classification_rationale"] == "no replication"
    assert values["evidence_summary"] == MENDELIAN["evidence"]["evidence_summary"]
    both = gc._values(
        _row(
            row,
            computed_verdict="definitive",
            final_classification="moderate",
            curator_classification_rationale="no replication",
        ),
        [],
    )
    assert both["classification_rationale"] == "no replication"
    with pytest.raises(ValueError, match="at least one PMID"):
        gc._values(_row(row, pmids=[], curator_classification_rationale="x"), [])


def test_values_credit_software_agents_and_keep_the_override_reason() -> None:
    software = {"contributor": {"name": "claude-opus", "agentType": "software"}}
    row = _row(
        MENDELIAN,
        contributions=[software, {"contributor": {"name": "x", "agentType": "person"}}],
        computed_verdict="limited",
        final_classification="moderate",
        curator_classification_rationale="two large families",
    )
    values = gc._values(row, [])
    assert values["ai_agents"] == ["claude-opus"]
    judge = {"contributor": {"name": "judge", "agentType": "software"}}
    reviewed = row["contributions"] + [
        {**judge, "activityType": {"name": "assessor"}},
        {**judge, "activityType": {"name": "approver"}},
    ]
    # the approving agent is the reviewer, not a curation author
    assert gc._values(_row(row, contributions=reviewed), [])["ai_agents"] == ["claude-opus"]
    assert values["external_curator"] == MENDELIAN["curator_name"]
    assert values["classification_rationale"] == "two large families"
    assert "two large families" not in values["evidence_summary"]
    agreed = gc._values(_row(row, final_classification="limited"), [])
    assert agreed["classification_rationale"] is None  # nothing departs, nothing to explain


@pytest.mark.integration
def test_each_named_risk_allele_is_its_own_entity(db_session, genes, admin) -> None:
    def allele(cid: str, name: str | None) -> dict:
        return _row(
            SUSCEPTIBILITY, curation_id=f"11111111-0000-4000-8000-0000000000{cid}", risk_allele=name
        )

    report = gc.import_export(
        db_session, [allele("b1", "rs1 A"), allele("b2", "rs2 G"), allele("b3", "rs1 A")], admin
    )
    assert [c["curation_id"][-2:] for c in report["created"]] == ["b1", "b2"]
    assert [c["curation_id"][-2:] for c in report["conflicts"]] == ["b3"]
    assert {r.risk_allele for r in _records(db_session)} == {"rs1 A", "rs2 G"}
    with pytest.raises(ValueError, match="risk_allele is only for a susceptibility"):
        gc._values(_row(MENDELIAN, risk_allele="rs1 A"), [])


@pytest.mark.integration
def test_a_long_risk_allele_imports(db_session, genes, admin) -> None:
    long_allele = "a" * 110  # as long as the APOL1 allele the old 100-character limit rejected
    with pytest.raises(ValueError, match="at most 255 characters"):
        gc._values(_row(SUSCEPTIBILITY, risk_allele="x" * 256), [])
    report = gc.import_export(db_session, [_row(SUSCEPTIBILITY, risk_allele=long_allele)], admin)
    assert len(report["created"]) == 1 and not report["rejected"]
    assert [r.risk_allele for r in _records(db_session)] == [long_allele]


def test_values_keep_a_long_synopsis() -> None:
    evidence = {**copy.deepcopy(MENDELIAN["evidence"]), "evidence_summary": "x" * 3000}
    assert len(gc._values(_row(MENDELIAN, evidence=evidence), [])["evidence_summary"]) == 3000


def test_values_read_gc_iteration8_fields() -> None:
    """GC #619: undetermined MOI exports the HPO root, association points get a field."""
    row = _row(
        SUSCEPTIBILITY,
        moi_hpo_id="HP:0000005",
        mode_of_inheritance="UNDETERMINED",
        association_score=6,
        scores={"association_total": 1},
    )
    values = gc._values(row, [])
    assert (values["moi"], values["scores"]["association"]) == (None, 6)
    no_id = _row(SUSCEPTIBILITY, moi_hpo_id=None, mode_of_inheritance="HP:0000005")
    assert gc._values(no_id, [])["moi"] is None


AI_ROW = {"approval_kind": "ai", "approval_model": "model-x"}


@pytest.mark.integration
def test_ai_approved_import_is_published_pending_human_review(db_session, genes, admin) -> None:
    gc.import_export(db_session, [_row(MENDELIAN, **AI_ROW), SUSCEPTIBILITY], admin)
    ai, human = _records(db_session)
    assert (ai.status, ai.reviewer_id, ai.approval_kind, ai.approval_model) == (
        "published",
        None,
        "ai",
        "model-x",
    )
    assert ai.published_at is not None and ai.human_reviewed_at is None
    assert (human.status, human.approval_kind, human.approval_model) == ("draft", "human", None)
    assert workflow.to_response(ai)["human_reviewer_name"] is None


@pytest.mark.integration
async def test_human_review_endpoint(async_client, db_session, genes, admin, curator) -> None:
    gc.import_export(db_session, [_row(MENDELIAN, **AI_ROW)], admin)
    [record] = _records(db_session)
    url = f"/api/curation/associations/{record.id}/human-review"
    seen = {"expected_updated_at": record.updated_at.isoformat()}
    viewer = get_or_create_user(db_session, "gc639_v", "gc639_v@example.com", "Pw-1!", "viewer")
    assert (await async_client.post(url, json=seen, headers=_bearer(viewer))).status_code == 403
    stale = {"expected_updated_at": "2000-01-01T00:00:00+00:00"}
    assert (await async_client.post(url, json=stale, headers=_bearer(curator))).status_code == 409
    with pytest.raises(workflow.PermissionDeniedError):  # the import account never reviews
        workflow.human_review(
            db_session, record.id, ReviewDecision(**seen), gc.import_account(db_session)
        )
    db_session.rollback()

    async def pending() -> set[int]:
        resp = await async_client.get(
            "/api/curation/associations/workflow",
            params={"pending_human": True},
            headers=_bearer(curator),
        )
        return {r["id"] for r in resp.json()["data"]}

    assert record.id in await pending()
    curator.display_consent = True
    db_session.flush()
    response = await async_client.post(url, json=seen, headers=_bearer(curator))
    assert response.status_code == 200, response.text
    assert record.id not in await pending()
    body = response.json()
    assert body["human_reviewed_at"] and body["human_reviewer_name"]
    assert body["approval_kind"] == "ai" and body["status"] == "published"
    again = {"expected_updated_at": body["updated_at"]}
    assert (await async_client.post(url, json=again, headers=_bearer(curator))).status_code == 409
    db_session.refresh(record)
    assert [a for a, _ in _events(db_session, record)] == ["gc_import", "human_review"]


@pytest.mark.integration
def test_republishing_an_ai_import_does_not_mark_human_reviewed(
    db_session, genes, admin, curator
) -> None:
    second = get_or_create_user(db_session, "gc639_c2", "gc639_c2@example.com", "Pw-1!", "curator")
    gc.import_export(db_session, [_row(MENDELIAN, **AI_ROW)], admin)
    [record] = _records(db_session)
    seen = ReviewDecision(expected_updated_at=record.updated_at)
    workflow.return_to_draft(db_session, record.id, seen, second)
    workflow.update(db_session, record.id, AssociationUpdate(evidence_summary="Checked"), curator)
    workflow.submit(db_session, record.id, curator)
    _publish(db_session, record, second)
    assert record.approval_kind == "ai"
    assert record.human_reviewer_id is None
    assert record.human_reviewed_at is None


@pytest.mark.integration
def test_a_recuration_replaces_its_earlier_import(db_session, genes, admin, curator) -> None:
    gc.import_export(db_session, [MENDELIAN], admin)
    [old] = _records(db_session)
    workflow.submit(db_session, old.id, curator)
    _publish(db_session, old, curator)
    new_id = "11111111-0000-4000-8000-0000000000d1"
    recurated = _row(MENDELIAN, **AI_ROW, curation_id=new_id, curator_name="Agent C")
    report = gc.import_export(db_session, [recurated], admin)
    assert [r["record_id"] for r in report["replaced"]] == [old.id]
    [record] = _records(db_session)
    assert (record.id, record.external_id, record.external_curator) == (old.id, new_id, "Agent C")
    assert (record.status, record.approval_kind, record.reviewer_id) == ("published", "ai", None)
    actions = [a for a, _ in _events(db_session, record)]
    assert actions == ["gc_import", "submit", "publish", "gc_reimport"]
    # the replaced curation in an old file does not come back
    again = gc.import_export(db_session, [MENDELIAN, recurated], admin)
    assert len(again["already_imported"]) == 2 and again["replaced"] == []
    assert _records(db_session)[0].external_id == new_id


def test_values_carry_the_curated_clinical_group() -> None:
    def group(raw: object) -> tuple[object, list[str]]:
        evidence = {**copy.deepcopy(MENDELIAN["evidence"]), "clinical_group": raw}
        dropped: list[str] = []
        value = gc._values(_row(MENDELIAN, evidence=evidence), dropped)["clinical_group"]
        return value, [d for d in dropped if d.startswith("clinical_group")]

    raw = {"primary": "cakut", "secondary": ["cyst_cilio", "complement", "cakut"], "rationale": ""}
    both = {"primary": "cakut", "secondary": ["complement", "cyst_cilio"], "rationale": None}
    assert group(raw) == (both, [])
    note = "Renal hypoplasia; GeneFoundry HPO lookup."
    value, dropped = group({"primary": "cyst_cilio", "rationale": note})
    assert value == {"primary": "cyst_cilio", "secondary": [], "rationale": None}  # note dropped
    assert dropped == ["clinical_group.rationale (working note)"]
    value, dropped = group({"primary": "kidney", "secondary": []})
    assert value is None and dropped[0].startswith("clinical_group (")  # dropped, not rejected
    assert group({"secondary": ["cakut"]}) == (None, ["clinical_group (no primary group)"])
    assert group(None) == (None, [])


@pytest.mark.integration
def test_a_changed_reexport_refreshes_an_untouched_import(
    db_session, genes, admin, curator
) -> None:
    gc.import_export(db_session, [MENDELIAN], admin)
    evidence = {**copy.deepcopy(MENDELIAN["evidence"]), "clinical_group": {"primary": "cakut"}}
    changed = _row(MENDELIAN, evidence=evidence)
    assert gc.import_export(db_session, [changed], admin)["replaced"]
    [record] = _records(db_session)
    assert record.clinical_group == {"primary": "cakut", "secondary": [], "rationale": None}
    unchanged = gc.import_export(db_session, [changed], admin)
    assert unchanged["replaced"] == [] and len(unchanged["already_imported"]) == 1
    # once a KGDB curator edits the record, Gene Curator no longer overwrites it
    workflow.update(db_session, record.id, AssociationUpdate(evidence_summary="edited"), curator)
    evidence["clinical_group"] = {"primary": "tubulopathy"}
    again = gc.import_export(db_session, [_row(MENDELIAN, evidence=evidence)], admin)
    assert again["replaced"] == []
    db_session.refresh(record)
    assert (record.evidence_summary, record.clinical_group["primary"]) == ("edited", "cakut")


# A gene-level "no primary kidney association" assessment (#535)
NO_ASSOCIATION = _row(
    MENDELIAN,
    curation_id="11111111-0000-4000-8000-0000000000e1",
    url="https://gene-curator.example.org/curations/11111111-0000-4000-8000-0000000000e1",
    entity_key="",
    relationship_type="no_association",
    approved_symbol="GC448B",
    hgnc_id="HGNC:99944802",
    mondo_id=None,
    disease_name=None,
    mode_of_inheritance=None,
    moi_hpo_id=None,
    computed_verdict="no_primary_kidney_association",
    final_classification="no_primary_kidney_association",
    genetic_score=None,
    experimental_score=None,
    total_score=None,
    pmids=["31000009"],
    contributions=[
        {"contributor": {"name": "agent-a", "agentType": "software"}, "activityType": {}}
    ],
    methodology={"schema_name": "KGDB No Kidney Association Curation", "version": 1},
    evidence={
        "rationale": "No curated disease of the gene has a primary kidney phenotype.",
        "sources_checked": [
            {"source": "clingen", "finding": "No curation.", "record_ids": [], "pmid": None},
            {
                "source": "literature",
                "finding": "Kidney disease only in contiguous deletions.",
                "pmid": "31000009",
                "evidence_quote": "deleted together with COL4A5",
            },
            {"source": "pubmed", "finding": "unknown source"},
            "not an object",
        ],
        "non_kidney_entities": [
            {
                "disease_name": "Hearing loss",
                "mondo_id": "MONDO_0000001",
                "mode_of_inheritance": "AD",
                "note": "",
                "kidney_phenotype_via": "contiguous deletion with COL4A5",
            },
            {"mondo_id": "MONDO:0000002"},
        ],
        "evidence_summary": "Looked up with GeneFoundry MCP tools. Not a kidney gene.",
    },
)
ASSESSMENTS = "/api/curation/associations/"


def _assessments(db_session) -> list:
    return db_session.query(gc.Assessment).order_by(gc.Assessment.id).all()


def test_no_association_rows_match_the_pinned_schema() -> None:
    assert len(gc.parse_export(json.dumps(_page(NO_ASSOCIATION)).encode())) == 1


@pytest.mark.integration
def test_no_association_is_created_refreshed_and_archived(db_session, genes, admin) -> None:
    report = gc.import_export(db_session, [NO_ASSOCIATION, MENDELIAN], admin)
    assert len(report["no_association_created"]) == 1 and len(report["created"]) == 1
    [row] = _assessments(db_session)
    assert (row.gene_id, row.status, row.external_id) == (
        genes[1].id,
        "active",
        NO_ASSOCIATION["curation_id"],
    )
    assert row.methodology == "KGDB No Kidney Association Curation"
    assert (row.external_curator, row.external_reviewer) == ("Alice Curator", "Bob Reviewer")
    assert (row.ai_agents, row.approval_kind) == (["agent-a"], "human")
    assert row.evidence_summary == "Not a kidney gene."  # the working note is dropped
    assert [s["source"] for s in row.sources_checked] == ["clingen", "literature"]
    assert row.sources_checked[1]["pmid"] == "PMID:31000009"
    assert row.non_kidney_entities == [
        {
            "disease_name": "Hearing loss",
            "mondo_id": "MONDO:0000001",
            "mode_of_inheritance": "AD",
            "kidney_phenotype_via": "contiguous deletion with COL4A5",
        }
    ]
    [entry] = [d for d in report["dropped_fields"] if d["gene_symbol"] == "GC448B"]
    assert len(entry["fields"]) == 4 and "evidence_summary (working note)" in entry["fields"]

    unchanged = gc.import_export(db_session, [NO_ASSOCIATION], admin)
    assert len(unchanged["already_imported"]) == 1 and not unchanged["no_association_replaced"]
    evidence = {**NO_ASSOCIATION["evidence"], "rationale": "Re-curated: still no kidney disease."}
    changed = _row(NO_ASSOCIATION, evidence=evidence, **AI_ROW)
    assert len(gc.import_export(db_session, [changed], admin)["no_association_replaced"]) == 1
    db_session.refresh(row)
    assert (row.rationale, row.approval_kind, row.approval_model) == (
        "Re-curated: still no kidney disease.",
        "ai",
        "model-x",
    )

    archived = _row(NO_ASSOCIATION, status="archived", archive_reason="Curation deleted")
    assert len(gc.import_export(db_session, [archived], admin)["no_association_archived"]) == 1
    db_session.refresh(row)
    assert row.status == "archived"
    # an old file never brings an archived assessment back
    assert gc.import_export(db_session, [NO_ASSOCIATION], admin)["already_imported"]
    assert [r.status for r in _assessments(db_session)] == ["archived"]


@pytest.mark.integration
def test_a_newer_assessment_archives_the_older_one(db_session, genes, admin) -> None:
    gc.import_export(db_session, [NO_ASSOCIATION], admin)
    newer = _row(NO_ASSOCIATION, curation_id="11111111-0000-4000-8000-0000000000e2")
    assert len(gc.import_export(db_session, [newer], admin)["no_association_replaced"]) == 1
    assert [(r.external_id, r.status) for r in _assessments(db_session)] == [
        (NO_ASSOCIATION["curation_id"], "archived"),
        (newer["curation_id"], "active"),
    ]


@pytest.mark.integration
async def test_a_curated_association_takes_precedence(
    async_client, db_session, genes, admin
) -> None:
    # The assessment shows on the gene's list while the gene has no published association
    gc.import_export(db_session, [NO_ASSOCIATION], admin)
    body = (await async_client.get(ASSESSMENTS, params={"gene_symbol": "gc448b"})).json()
    assert body["data"] == [] and body["no_association"]["rationale"].startswith("No curated")
    assert body["no_association"]["sources_checked"][1]["pmid"] == "PMID:31000009"
    assert (await async_client.get(ASSESSMENTS)).json()["no_association"] is None
    # A published association of the gene hides it
    published = _row(
        MENDELIAN,
        **AI_ROW,
        curation_id="11111111-0000-4000-8000-0000000000e4",
        approved_symbol="GC448B",
        hgnc_id="HGNC:99944802",
    )
    gc.import_export(db_session, [published], admin)
    body = (await async_client.get(ASSESSMENTS, params={"gene_symbol": "GC448B"})).json()
    assert len(body["data"]) == 1 and body["no_association"] is None
    # and an assessment for a gene with a curated association is not imported
    other = _row(
        NO_ASSOCIATION,
        curation_id="11111111-0000-4000-8000-0000000000e3",
        approved_symbol="GC448A",
        hgnc_id="HGNC:99944801",
    )
    gc.import_export(db_session, [MENDELIAN], admin)
    report = gc.import_export(db_session, [other], admin)
    assert "takes precedence" in report["conflicts"][0]["reason"]
    assert len(_assessments(db_session)) == 1


@pytest.mark.integration
def test_bad_no_association_rows_are_rejected_not_fatal(db_session, genes, admin) -> None:
    def bad(n: int, **changes) -> dict:
        return _row(
            NO_ASSOCIATION, curation_id=f"11111111-0000-4000-8000-0000000000f{n}", **changes
        )

    rows = [
        bad(1, final_classification="definitive"),
        bad(2, evidence=None),
        bad(3, evidence={**NO_ASSOCIATION["evidence"], "rationale": "Checked via the MCP tool."}),
        bad(4, evidence={**NO_ASSOCIATION["evidence"], "sources_checked": "clingen"}),
        bad(5, status="archived"),  # never imported, so nothing to archive
        MENDELIAN,
    ]
    report = gc.import_export(db_session, rows, admin)
    assert len(report["rejected"]) == 5 and len(report["created"]) == 1
    assert _assessments(db_session) == []


def test_no_association_record_ids_string_is_split(db_session, genes, admin) -> None:
    # Gene Curator exports record_ids as one "; "-separated string; the row must survive
    row = copy.deepcopy(NO_ASSOCIATION)
    row["evidence"]["sources_checked"][0]["record_ids"] = "CGGV:assertion_1; HGNC:59, ORPHA:552"
    report = gc.import_export(db_session, [row], admin)
    assert len(report["no_association_created"]) == 1
    assert not any("record_ids" in f for d in report["dropped_fields"] for f in d["fields"])


@pytest.mark.integration
def test_lumping_splitting_is_imported_sanitized_and_normalized(db_session, genes, admin) -> None:
    row = _row(
        MENDELIAN,
        curation_id="11111111-0000-4000-8000-000000000099",
        precuration_url="https://curator.example/scopes/s1/precurations/p1",
        lumping_splitting={
            "applicable": True,
            "decision": "LUMP",
            "rationale": (
                "Same loss-of-function mechanism across overlapping ciliopathy subtypes. "
                "Checked via the MCP tool."
            ),
            "replaced_mondo_ids": ["mondo_0009562", "MONDO:0011518"],
        },
    )
    report = gc.import_export(db_session, [row], admin)
    assert len(report["created"]) == 1
    rec = db_session.query(GDA).filter_by(external_id=row["curation_id"]).one()
    assert rec.evidence_data is not None
    assert rec.evidence_data["lumping_splitting"] == {
        "applicable": True,
        "decision": "lump",
        "rationale": "Same loss-of-function mechanism across overlapping ciliopathy subtypes.",
        "replaced_mondo_ids": ["MONDO:0009562", "MONDO:0011518"],
        "precuration_url": "https://curator.example/scopes/s1/precurations/p1",
    }
    assert any(
        "lumping_splitting.rationale (working note)" in d["fields"]
        for d in report["dropped_fields"]
    )
