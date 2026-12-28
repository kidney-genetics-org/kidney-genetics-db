"""Evidence and data source endpoints read gene_scores instead of rescoring all evidence, and
the data source aggregates are cached only while gene_evidence is unchanged."""

from unittest.mock import patch

import pytest
from sqlalchemy import event, text

from app.api.endpoints import datasources


def _gene(db, symbol: str, number: int) -> int:
    return db.execute(
        text(
            "INSERT INTO genes (hgnc_id, approved_symbol, aliases) VALUES (:h, :s, '{}') RETURNING id"
        ),
        {"h": f"HGNC:{number}", "s": symbol},
    ).scalar_one()


def _evidence(db, gene_id: int, source: str, data: str) -> int:
    return db.execute(
        text(
            "INSERT INTO gene_evidence (gene_id, source_name, source_detail, evidence_data) "
            "VALUES (:g, :s, :s, CAST(:d AS jsonb)) RETURNING id"
        ),
        {"g": gene_id, "s": source, "d": data},
    ).scalar_one()


@pytest.fixture
def statements(test_engine):
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        seen.append(statement)

    event.listen(test_engine, "before_cursor_execute", record)
    yield seen
    event.remove(test_engine, "before_cursor_execute", record)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_evidence_scores_follow_the_matview(async_client, db_session, statements):
    gene_id = _gene(db_session, "ZZMATVIEW1", 99000901)
    clingen = _evidence(db_session, gene_id, "ClinGen", '{"classifications": ["Strong"]}')

    async def scores() -> dict[int, float | None]:
        response = await async_client.get("/api/genes/ZZMATVIEW1/evidence")
        assert response.status_code == 200
        return {int(e["id"]): e["attributes"]["normalized_score"] for e in response.json()["data"]}

    assert await scores() == {clingen: None}  # gene not in the view yet: unscored, not 0

    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
    assert await scores() == {clingen: 0.8}

    # Same score as the gene header until the next refresh, and null for a source added since
    db_session.execute(
        text("""UPDATE gene_evidence SET evidence_data = '{"classifications": ["Limited"]}'
                WHERE id = :e"""),
        {"e": clingen},
    )
    hpo = _evidence(db_session, gene_id, "HPO", '{"hpo_terms": ["HP:0000107"]}')
    assert await scores() == {clingen: 0.8, hpo: None}
    header = (await async_client.get("/api/genes/ZZMATVIEW1")).json()["data"]["attributes"]
    assert header["score_breakdown"] == {"ClinGen": 0.8}

    top = await async_client.get("/api/datasources/ClinGen")
    assert top.status_code == 200
    assert not [s for s in statements if "combined_evidence_scores" in s and "REFRESH" not in s]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_source_top_genes_are_ordered_by_matview_score(async_client, db_session):
    db_session.execute(text("DELETE FROM gene_evidence WHERE source_name = 'ClinGen'"))
    for number, (symbol, classification) in enumerate(
        [("ZZTOPB", "Strong"), ("ZZTOPA", "Strong"), ("ZZTOPC", "Definitive")]
    ):
        gene_id = _gene(db_session, symbol, 99000910 + number)
        _evidence(db_session, gene_id, "ClinGen", f'{{"classifications": ["{classification}"]}}')
    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))

    top = (await async_client.get("/api/datasources/ClinGen")).json()["data"]["top_genes"]
    assert [(g["symbol"], g["score"]) for g in top] == [
        ("ZZTOPC", 1.0),
        ("ZZTOPA", 0.8),
        ("ZZTOPB", 0.8),
    ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_datasource_aggregates_are_recomputed_only_when_evidence_changes(
    async_client, db_session
):
    async def publications() -> int:
        response = await async_client.get("/api/datasources/")
        assert response.status_code == 200
        sources = {s["name"]: s for s in response.json()["data"]["sources"]}
        return sources["PubTator"]["stats"]["metadata"]["publications"]

    db_session.execute(text("DELETE FROM gene_evidence WHERE source_name = 'PubTator'"))
    first, second = _gene(db_session, "ZZAGG1", 99000921), _gene(db_session, "ZZAGG2", 99000922)
    _evidence(db_session, first, "PubTator", '{"pmids": ["1", "2"], "publication_count": 2}')
    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))

    with patch.object(
        datasources, "_query_evidence_aggregates", wraps=datasources._query_evidence_aggregates
    ) as query:
        assert await publications() == 2
        assert await publications() == 2
        assert query.call_count == 1

        added = _evidence(
            db_session, second, "PubTator", '{"pmids": ["2", "3"], "publication_count": 2}'
        )
        assert await publications() == 3

        # An in-place update, older than the newest row (as committed by a slower transaction)
        db_session.execute(
            text("""UPDATE gene_evidence SET evidence_data = '{"pmids": ["1", "2", "3", "4"]}',
                    updated_at = updated_at - interval '1 minute' WHERE id = :e"""),
            {"e": added},
        )
        assert await publications() == 4

        db_session.execute(text("DELETE FROM gene_evidence WHERE id = :e"), {"e": added})
        assert await publications() == 2


@pytest.mark.integration
@pytest.mark.asyncio
async def test_annotation_summary_is_current_after_a_matview_refresh(async_client, db_session):
    gene_id = _gene(db_session, "ZZSUMMARY", 99000931)
    db_session.execute(
        text(
            "INSERT INTO gene_annotations (gene_id, source, version, annotations) "
            """VALUES (:g, 'gnomad', '1', '{"pLI": 0.25}')"""
        ),
        {"g": gene_id},
    )

    async def pli() -> float:
        db_session.execute(text("REFRESH MATERIALIZED VIEW gene_annotations_summary"))
        response = await async_client.get(f"/api/annotations/genes/{gene_id}/annotations/summary")
        assert response.status_code == 200
        return float(response.json()["constraint_scores"]["pli"])

    assert await pli() == 0.25
    db_session.execute(
        text("""UPDATE gene_annotations SET annotations = '{"pLI": 0.75}' WHERE gene_id = :g"""),
        {"g": gene_id},
    )
    assert await pli() == 0.75


@pytest.mark.integration
@pytest.mark.asyncio
async def test_aggregates_without_clingen_counts_are_served_but_not_cached(
    async_client, db_session
):
    _evidence(db_session, _gene(db_session, "ZZPART", 99000941), "ClinGen", '{"validities": []}')
    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
    complete = datasources._query_evidence_aggregates(db_session)

    async def clingen_metadata() -> dict:
        response = await async_client.get("/api/datasources/")
        assert response.status_code == 200
        sources = {s["name"]: s for s in response.json()["data"]["sources"]}
        return sources["ClinGen"]["stats"]["metadata"]

    with patch.object(datasources, "_query_evidence_aggregates") as query:
        query.return_value = {**complete, "ClinGen": None}  # what a failed ClinGen query leaves
        assert await clingen_metadata() == {}
        query.return_value = complete
        assert "expert_panels" in await clingen_metadata()
