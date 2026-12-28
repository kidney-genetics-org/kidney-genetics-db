"""Public endpoints never run SQL on the event loop thread: with the connection pool
exhausted, each such query froze the whole server for the 10 s pool timeout."""

import asyncio
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app.core.dependencies import require_curator
from app.core.logging import get_context
from app.core.security import create_access_token
from app.main import app
from tests.fixtures.auth import get_or_create_user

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


@pytest.fixture
def release(db_session, tmp_path, monkeypatch) -> str:
    monkeypatch.setattr("app.core.config.settings.EXPORT_DIR", str(tmp_path))
    return insert_release(db_session, tmp_path)


def insert_release(connection, export_dir: Path) -> str:
    """Version of a published release whose export holds one gene."""
    export = export_dir / "kidney-genetics-db_2998.1.json"
    export.write_text(
        '{"genes": [{"approved_symbol": "ZZREL", "hgnc_id": "HGNC:1", "aliases": []}]}'
    )
    connection.execute(
        text(
            "INSERT INTO data_releases "
            "(version, status, published_at, gene_count, export_file_path) "
            "VALUES ('2998.1', 'published', now(), 1, :path)"
        ),
        {"path": str(export)},
    )
    return "2998.1"


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@contextmanager
def _statements(engine):
    """Collects (on the event loop?, SQL) of every statement."""
    statements: list[tuple[bool, str]] = []

    def record(_conn, _cursor, statement, *_args):
        if "system_logs" not in statement:
            statements.append((_on_event_loop(), statement))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.fixture
def admin_headers(db_session) -> dict[str, str]:
    admin = get_or_create_user(db_session, "offloop", "offloop@example.org", "Pw-12345!", "admin")
    return {"Authorization": f"Bearer {create_access_token(subject=admin.username)}"}


@pytest.fixture
def running_source(db_session) -> None:
    db_session.execute(
        text(
            "INSERT INTO data_source_progress (source_name, status, items_processed, items_added, "
            "items_updated, items_failed) VALUES ('ZZSRC', 'running', 0, 0, 0, 0)"
        )
    )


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
        ("GET", "/api/releases/", None),
        ("GET", "/api/releases/2998.1", None),
        ("GET", "/api/releases/2998.1/genes", None),
        ("GET", "/api/releases/2998.1/export", None),
        ("GET", "/api/progress/status", None),
        ("GET", "/api/progress/status/ZZSRC", None),
        ("GET", "/api/progress/dashboard", None),
        ("GET", "/api/ingestion/DiagnosticPanels/status", None),
        ("GET", "/api/ingestion/DiagnosticPanels/identifiers", None),
    ],
)
async def test_no_sql_on_the_event_loop_thread(
    async_client, test_engine, gene_id, release, running_source, method, url, body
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


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("GET", "/api/releases/", None),
        ("POST", "/api/releases/?version=2998.2", None),
        ("PATCH", "/api/releases/{draft}", {"release_notes": "new"}),
        ("POST", "/api/progress/trigger/ZZSRC", None),
        ("POST", "/api/progress/pause/ZZSRC", None),
        ("POST", "/api/progress/resume/ZZSRC", None),
        ("GET", "/api/auth/me", None),
        ("GET", "/api/auth/users", None),
        ("PATCH", "/api/auth/me", {"affiliation": "Off Loop"}),
        ("POST", "/api/auth/logout", None),
        ("GET", "/api/staging/staging/pending", None),
        ("GET", "/api/staging/staging/stats", None),
        ("GET", "/api/staging/normalization/stats", None),
        ("GET", "/api/staging/normalization/logs", None),
        ("GET", "/api/ingestion/DiagnosticPanels/uploads", None),
        ("GET", "/api/ingestion/DiagnosticPanels/audit", None),
        ("GET", "/api/admin/backups/{backup}", None),
        ("POST", "/api/annotations/pipeline/validate", None),
        ("POST", "/api/annotations/pipeline/update?strategy=full", None),
        ("POST", "/api/annotations/genes/{gene}/annotations/update", None),
        ("DELETE", "/api/annotations/reset?source=zz", None),
    ],
)
async def test_no_sql_on_the_event_loop_thread_when_signed_in(
    async_client, test_engine, db_session, gene_id, running_source, admin_headers, method, url, body
):
    ids = {
        "gene": gene_id,
        "draft": db_session.execute(
            text(
                "INSERT INTO data_releases (version, status) VALUES ('2998.3', 'draft') RETURNING id"
            )
        ).scalar_one(),
        "backup": db_session.execute(
            text(
                "INSERT INTO backup_jobs (filename, file_path, status, trigger_source, format, "
                "compression_level, parallel_jobs, include_logs, include_cache) "
                "VALUES ('zz.dump', '/zz.dump', 'completed', 'manual_api', 'custom', 1, 1, "
                "false, false) RETURNING id"
            )
        ).scalar_one(),
    }
    updates = "app.api.endpoints.annotation_updates."
    with (
        patch("app.core.background_tasks.task_manager.run_source", AsyncMock()),
        patch(updates + "_run_pipeline_update", AsyncMock()),
        patch(updates + "_update_single_source", AsyncMock()),
        patch(updates + "_run_annotation_reset", AsyncMock()),
        _statements(test_engine) as statements,
    ):
        response = await async_client.request(
            method, url.format(**ids), json=body, headers=admin_headers
        )

    assert response.status_code == 200, response.text
    assert statements
    assert [sql for on_loop, sql in statements if on_loop] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sign_in_runs_off_the_event_loop_thread(async_client, test_engine, admin_headers):
    with _statements(test_engine) as statements:
        login = await async_client.post(
            "/api/auth/login", data={"username": "offloop", "password": "Pw-12345!"}
        )
        refresh = await async_client.post(
            "/api/auth/refresh",
            headers={"X-Requested-With": "XMLHttpRequest"},
            cookies={"refresh_token": login.cookies["refresh_token"]},
        )

    assert (login.status_code, refresh.status_code) == (200, 200)
    assert [sql for on_loop, sql in statements if on_loop] == []


@pytest.mark.integration
def test_websocket_initial_status_is_read_off_the_event_loop_thread(
    db_session, test_engine, running_source, admin_headers
):
    @contextmanager
    def session():
        yield db_session

    token = admin_headers["Authorization"].removeprefix("Bearer ")
    client = TestClient(app)  # no context manager: the startup tasks must not run
    with (
        patch("app.api.endpoints.progress.SessionLocal", session),
        _statements(test_engine) as statements,
        client.websocket_connect("/api/progress/ws") as ws,
    ):
        ws.send_json({"type": "auth", "token": token})
        status = ws.receive_json()

    assert status["type"] == "initial_status"
    assert statements
    assert [sql for on_loop, sql in statements if on_loop] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_endpoint_logs_keep_the_signed_in_user(async_client, db_session, admin_headers):
    """A context bound in a worker thread would be lost: the user is bound on the event loop."""
    user_ids = []
    with patch("app.api.endpoints.releases.logger") as logger:
        logger.sync_info.side_effect = lambda *_a, **_k: user_ids.append(
            get_context().get("user_id")
        )
        assert (await async_client.get("/api/releases/", headers=admin_headers)).status_code == 200
    user_id = db_session.execute(
        text("SELECT id FROM users WHERE username = 'offloop'")
    ).scalar_one()
    assert user_ids == [user_id]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_annotation_reset_deletes_off_the_event_loop_thread(db_session, test_engine, gene_id):
    from app.api.endpoints.annotation_updates import _run_annotation_reset

    with (
        patch("app.core.database.SessionLocal", lambda: db_session),
        patch.object(db_session, "close"),
        patch(
            "app.pipeline.annotation_pipeline.AnnotationPipeline._refresh_materialized_view",
            AsyncMock(),
        ),
        patch("app.core.cache_service.get_cache_service", lambda _db: AsyncMock()),
        _statements(test_engine) as statements,
    ):
        await _run_annotation_reset("hpo", [gene_id], "t", None)

    assert any(sql.startswith("DELETE FROM gene_annotations") for _, sql in statements)
    assert [sql for on_loop, sql in statements if on_loop] == []
