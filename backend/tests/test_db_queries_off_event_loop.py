"""Public endpoints never run SQL on the event loop thread: with the connection pool
exhausted, each such query froze the whole server for the 10 s pool timeout."""

import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, text

from app.core.dependencies import require_curator
from app.main import app

HP_JSON = Path(__file__).parent / "fixtures" / "hpo" / "hp_golden_subset.json"


@pytest.fixture
def gene_id(db_session) -> int:
    gene_id = db_session.execute(
        text(
            "INSERT INTO genes (hgnc_id, approved_symbol, aliases) "
            "VALUES ('HGNC:99000801', 'ZZOFFLOOP', '{}') RETURNING id"
        )
    ).scalar_one()
    db_session.execute(
        text(
            "INSERT INTO gene_annotations (gene_id, source, version, annotations) VALUES "
            """(:g, 'hpo', '1', '{"kidney_phenotypes": [{"id": "HP:0000107"}]}')"""
        ),
        {"g": gene_id},
    )
    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_annotations_summary"))
    return gene_id


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("GET", "/version", None),
        ("GET", "/sitemap.xml", None),
        ("GET", "/api/annotations/genes/{id}/annotations", None),
        ("GET", "/api/annotations/genes/{id}/annotations/summary", None),
        ("GET", "/api/annotations/sources", None),
        ("GET", "/api/annotations/statistics", None),
        ("POST", "/api/annotations/batch", "ids"),
        ("POST", "/api/network/enrich/hpo", "cluster"),
        ("POST", "/api/network/enrich/hpo/batch", "communities"),
        ("POST", "/api/network/enrich/go", "cluster"),
        ("GET", "/api/genes/", None),
        ("GET", "/api/genes/ZZOFFLOOP/evidence", None),
        ("GET", "/api/datasources/", None),
    ],
)
async def test_no_sql_on_the_event_loop_thread(
    async_client, test_engine, gene_id, method, url, body
):
    import app.api.endpoints.seo as seo
    from app.services.enrichment_service import EnrichmentService

    seo._sitemap_cache = (b"", 0.0)
    payload = {
        "ids": [gene_id],
        "cluster": {"cluster_genes": [gene_id]},
        "communities": {"communities": [[gene_id]]},
    }
    loop_thread, statements = threading.get_ident(), []

    def record(_conn, _cursor, statement, *_args):
        if "system_logs" not in statement:
            statements.append((threading.get_ident(), statement))

    event.listen(test_engine, "before_cursor_execute", record)
    try:
        with (
            patch("app.api.endpoints.network_analysis.enrichment_service", EnrichmentService()),
            patch.object(EnrichmentService, "_run_gseapy_enrichr_safe") as enrichr,
            patch(
                "app.services.enrichment_service.download_pinned_hp_json",
                AsyncMock(return_value=HP_JSON),
            ),
        ):
            enrichr.return_value.results = []
            response = await async_client.request(
                method, url.format(id=gene_id), json=payload[body] if body else None
            )
    finally:
        event.remove(test_engine, "before_cursor_execute", record)
        seo._sitemap_cache = (b"", 0.0)

    assert response.status_code == 200
    assert statements
    assert [sql for thread, sql in statements if thread == loop_thread] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sitemap_xml_is_rendered_off_the_event_loop_thread(async_client, gene_id):
    import app.api.endpoints.seo as seo

    render, threads = seo._build_sitemap_xml, []

    def record(gene_data):
        threads.append(threading.get_ident())
        return render(gene_data)

    seo._sitemap_cache = (b"", 0.0)
    try:
        with patch.object(seo, "_build_sitemap_xml", side_effect=record):
            response = await async_client.get("/sitemap.xml")
    finally:
        seo._sitemap_cache = (b"", 0.0)
    assert b"/genes/ZZOFFLOOP<" in response.content
    assert threads
    assert threading.get_ident() not in threads


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gene_creation_runs_off_the_event_loop_thread(async_client, test_engine):
    app.dependency_overrides[require_curator] = lambda: None  # async_client clears the overrides
    loop_thread, statements = threading.get_ident(), []

    def record(_conn, _cursor, statement, *_args):
        if "genes" in statement:
            statements.append((threading.get_ident(), statement))

    event.listen(test_engine, "before_cursor_execute", record)
    try:
        response = await async_client.post(
            "/api/genes/", json={"approved_symbol": "ZZCREATE", "hgnc_id": "HGNC:99000802"}
        )
    finally:
        event.remove(test_engine, "before_cursor_execute", record)

    assert response.status_code == 200
    assert response.json()["data"]["attributes"]["approved_symbol"] == "ZZCREATE"
    assert any(sql.startswith("INSERT") for _, sql in statements)
    assert [sql for thread, sql in statements if thread == loop_thread] == []
