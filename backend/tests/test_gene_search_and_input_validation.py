"""Gene search matches symbols and HGNC IDs literally; malformed query values are 4xx."""

import pytest
from sqlalchemy import text


def _gene(db, symbol: str, hgnc: str) -> int:
    return db.execute(
        text(
            "INSERT INTO genes (hgnc_id, approved_symbol, aliases) VALUES (:h, :s, '{}') RETURNING id"
        ),
        {"h": hgnc, "s": symbol},
    ).scalar_one()


async def _search(client, term: str) -> set[str]:
    resp = await client.get(
        "/api/genes/",
        params={"filter[search]": term, "filter[hide_zero_scores]": "false", "page[size]": 100},
    )
    assert resp.status_code == 200
    return {g["attributes"]["approved_symbol"] for g in resp.json()["data"]}


@pytest.fixture
def scored_genes(db_session):
    """ZZSRCHERG and a second gene, both scored: their group is emerging_evidence."""
    for symbol, hgnc in (("ZZSRCHERG", "HGNC:99000771"), ("ZZSRCH_B", "HGNC:99000772")):
        db_session.execute(
            text(
                "INSERT INTO gene_evidence (gene_id, source_name, source_detail, evidence_data) "
                """VALUES (:g, 'HPO', 'HPO', '{"hpo_terms": ["HP:0000107"]}')"""
            ),
            {"g": _gene(db_session, symbol, hgnc)},
        )
    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
    return db_session


@pytest.mark.integration
@pytest.mark.asyncio
async def test_search_ignores_tier_and_group_names(async_client, scored_genes):
    found = await _search(async_client, "erg")  # also a substring of "emerging_evidence"
    assert "ZZSRCHERG" in found
    assert "ZZSRCH_B" not in found
    assert "ZZSRCH_B" not in await _search(async_client, "evidence")
    assert "ZZSRCH_B" in await _search(async_client, "99000772")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_search_treats_wildcards_literally(async_client, scored_genes):
    assert await _search(async_client, "ZZSRCH_") == {"ZZSRCH_B"}
    assert await _search(async_client, "ZZSRCH%") == set()
    assert await _search(async_client, "\\") == set()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_non_decimal_gene_id_is_a_validation_error(async_client):
    resp = await async_client.get("/api/genes/", params={"filter[ids]": "²"})
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_absurd_page_number_is_a_validation_error(async_client):
    assert (await async_client.get("/api/genes/?page[number]=1000000")).status_code == 200
    resp = await async_client.get("/api/genes/?page[number]=999999999999999999999")
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "/api/genes/?filter[search]=%00",
        "/api/genes/?filter[source]=HPO%00",
        "/api/genes/resolve?query=PKD1%00",
        "/api/genes/PKD1%00",
        "/api/genes/%00/evidence",
        "/api/annotations/genes/1/annotations?source=%00",
        "/api/statistics/source-overlaps?sources=HPO&sources=%00",
        "/api/datasources/%00",
        "/api/releases/?status=%00",
        "/api/releases/2026.1%00",
        "/api/curation/associations/?gene_symbol=PKD1%00",
        "/api/progress/status/HPO%00",
    ],
)
async def test_nul_byte_is_a_validation_error(async_client, url):
    resp = await async_client.get(url)
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "/api/datasources/NoSuchSource",
        "/api/progress/status/NoSuchSource",
        "/api/ingestion/NoSuchSource/status",
        "/api/ingestion/NoSuchSource/identifiers",
    ],
)
async def test_unknown_data_source_is_not_found(async_client, url):
    resp = await async_client.get(url)
    assert resp.status_code == 404
    assert "NoSuchSource" in resp.text


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["ENSG99000000771.12", "ensg99000000771", "ENSG99000000771"])
async def test_resolve_accepts_versioned_and_lower_case_ensembl_ids(
    async_client, db_session, query
):
    gene_id = _gene(db_session, "ZZENSG771", "HGNC:99000773")
    db_session.execute(
        text(
            "INSERT INTO gene_annotations (gene_id, source, version, annotations) "
            """VALUES (:g, 'hgnc', '1', '{"ensembl_gene_id": "ENSG99000000771"}')"""
        ),
        {"g": gene_id},
    )
    resp = await async_client.get("/api/genes/resolve", params={"query": query})
    assert resp.status_code == 200
    attributes = resp.json()["data"]["attributes"]
    assert (attributes["approved_symbol"], attributes["match_type"]) == ("ZZENSG771", "ensembl")
