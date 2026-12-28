"""Targeted regression tests for Group C pipeline & annotation source audit fixes."""

import asyncio
import gzip
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest

from app.core.hpo.annotations import HPOAnnotations
from app.core.percentile_service import PercentileService
from app.core.pipeline_orchestrator import PipelineOrchestrator
from app.core.retry_utils import RetryStrategy
from app.core.task_decorator import TaskMixin
from app.models.gene import Gene, GeneCuration, GeneEvidence
from app.pipeline.aggregate import _aggregate_evidence_metadata, update_all_curations
from app.pipeline.annotation_pipeline import AnnotationPipeline, UpdateStrategy
from app.pipeline.sources.annotations.base import BaseAnnotationSource
from app.pipeline.sources.annotations.descartes import DescartesAnnotationSource
from app.pipeline.sources.annotations.hgnc import HGNCAnnotationSource
from app.pipeline.sources.annotations.mpo_mgi import MPOMGIAnnotationSource
from app.pipeline.sources.unified.bulk_mixin import BulkDataSourceMixin, gunzip_to_sibling
from app.pipeline.sources.unified.clingen import ClinGenUnifiedSource
from app.pipeline.sources.unified.hpo import HPOUnifiedSource
from app.pipeline.sources.unified.kidney_assertions import _panel_genes
from app.pipeline.sources.unified.panelapp import PanelAppUnifiedSource
from app.pipeline.sources.unified.pubtator import PubTatorUnifiedSource

# ── 1. MPO/MGI: XML escaping & rate-limited shared HTTP client ───────────


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mpo_bulk_zygosity_escapes_xml_symbols() -> None:
    src = MPOMGIAnnotationSource(Mock())
    src._mpo_terms_cache = {"MP:0000519"}

    resp = MagicMock(status_code=200)
    resp.json.return_value = {"results": []}
    client = AsyncMock(post=AsyncMock(return_value=resp))

    with (
        patch.object(src, "get_http_client", AsyncMock(return_value=client)),
        patch.object(src, "apply_rate_limit", AsyncMock()),
    ):
        await src._bulk_query_zygosity({"G1": ["A&B<1>"]}, src._mpo_terms_cache)

    xml = client.post.call_args.kwargs["data"]["query"]
    assert "<value>A&amp;B&lt;1&gt;</value>" in xml


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mpo_single_zygosity_uses_rate_limit_and_shared_client() -> None:
    src = MPOMGIAnnotationSource(Mock())
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"results": [["Pkd1", "hm", "MP:0000519", "hydroureter"]]}
    client = AsyncMock(post=AsyncMock(return_value=resp))
    rate_limit = AsyncMock()
    base_res = {"mouse_orthologs": ["Pkd1"], "has_kidney_phenotype": True}

    with (
        patch.object(src, "query_mousemine_phenotypes", AsyncMock(return_value=base_res)),
        patch.object(src, "apply_rate_limit", rate_limit),
        patch.object(src, "get_http_client", AsyncMock(return_value=client)),
    ):
        result = await src.query_mousemine_zygosity_phenotypes("PKD1", {"MP:0000519"})

    assert result is not None
    assert result["has_kidney_phenotype"] is True
    rate_limit.assert_awaited_once()
    client.post.assert_awaited_once()


# ── 4. core/hpo/annotations.py: fail closed on non-404 errors ────────────


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hpo_get_term_annotations_404_returns_none_but_500_raises() -> None:
    ann = HPOAnnotations()
    req = httpx.Request("GET", "https://ontology.jax.org/api/network/annotation/HP:0000001")

    err_404 = httpx.HTTPStatusError(
        "not found", request=req, response=httpx.Response(404, request=req)
    )
    with patch.object(ann, "_get", AsyncMock(side_effect=err_404)):
        assert await ann.get_term_annotations("HP:0000001") is None

    err_500 = httpx.HTTPStatusError(
        "server", request=req, response=httpx.Response(500, request=req)
    )
    with patch.object(ann, "_get", AsyncMock(side_effect=err_500)):
        with pytest.raises(httpx.HTTPStatusError):
            await ann.get_term_annotations("HP:0000001")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hpo_batch_get_annotations_fails_closed_on_partial_failure() -> None:
    ann = HPOAnnotations()

    async def fake_get_term(hpo_id: str) -> Any:
        if hpo_id == "HP:0000002":
            raise httpx.ConnectError("network blip")
        return None  # 404 / empty is fine

    with patch.object(ann, "get_term_annotations", side_effect=fake_get_term):
        with pytest.raises(RuntimeError, match="1/2"):
            await ann.batch_get_annotations(["HP:0000001", "HP:0000002"], batch_size=2, delay=0)


# ── 5. descartes.py: fail once per run instead of N times ────────────────


@pytest.mark.unit
@pytest.mark.asyncio
async def test_descartes_ensure_data_loaded_fails_once_and_caches_error() -> None:
    src = DescartesAnnotationSource.__new__(DescartesAnnotationSource)
    src._load_from_cache = AsyncMock(return_value=None)  # type: ignore[method-assign]
    src._load_from_local_files = AsyncMock(return_value=False)  # type: ignore[method-assign]
    src.apply_rate_limit = AsyncMock()  # type: ignore[method-assign]
    forbidden = MagicMock(status_code=403, text="Forbidden")
    http_get = AsyncMock(return_value=forbidden)
    src.get_http_client = AsyncMock(return_value=MagicMock(get=http_get))  # type: ignore[method-assign]

    genes = [MagicMock(id=1, approved_symbol="PKD1"), MagicMock(id=2, approved_symbol="PKD2")]
    with pytest.raises(RuntimeError, match="403"):
        await src.fetch_batch(genes)

    # Second call raises cached _load_error immediately without touching HTTP again
    with pytest.raises(RuntimeError, match="403"):
        await src.fetch_annotation(genes[1])

    assert http_get.await_count == 1


# ── 6. pubtator.py: retryable HTTPStatusError, hyphenated symbols, db bind


@pytest.mark.unit
@pytest.mark.asyncio
async def test_pubtator_fetch_page_raises_http_status_error_for_retry() -> None:
    req = httpx.Request("GET", "https://example.org/search/")
    resp_503 = httpx.Response(503, request=req)
    resp_ok = httpx.Response(200, json={"results": []}, request=req)

    http = AsyncMock()
    http.get = AsyncMock(side_effect=[resp_503, resp_ok])
    src = PubTatorUnifiedSource(http_client=http)
    src.rate_limiter.wait = AsyncMock()  # type: ignore[method-assign]

    with patch("app.core.retry_utils.asyncio.sleep", AsyncMock()):
        data = await src._fetch_page(1, "kidney")

    assert data == {"results": []}
    assert http.get.await_count == 2


@pytest.mark.unit
def test_pubtator_extract_genes_handles_hyphenated_and_dotted_symbols() -> None:
    src = PubTatorUnifiedSource()
    hl = (
        "@GENE_NKX2-1 @GENE_7080 @@@NKX2-1@@@ and "
        "@GENE_HLA-DRB1 @GENE_3123 @@@HLA-DRB1@@@ and "
        "@GENE_MT-TL1 @GENE_4567 @@@MT-TL1@@@ and "
        "@GENE_RP11-1.2 @GENE_999 @@@RP11-1.2@@@"
    )
    extracted = src._extract_genes_from_highlight(hl)
    assert [g["symbol"] for g in extracted] == ["NKX2-1", "HLA-DRB1", "MT-TL1", "RP11-1.2"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_pubtator_update_data_binds_db_session_when_none() -> None:
    src = PubTatorUnifiedSource(db_session=None)
    assert src.db_session is None

    db = Mock()
    db.execute.return_value.fetchone.return_value = (1, 1)
    seen_sessions: list[Any] = []

    async def fake_stream(query: str, tracker: Any, mode: str) -> dict[str, Any]:
        seen_sessions.append(src.db_session)
        return {"processed_genes": 1, "genes_created": 0, "evidence_created": 0}

    with patch.object(src, "_stream_process_pubtator", side_effect=fake_stream):
        await src.update_data(db, tracker=None)

    assert seen_sessions == [db]
    assert src.db_session is None


# ── 7. annotation_pipeline.py, base.py, hgnc.py ──────────────────────────


@pytest.mark.unit
@pytest.mark.asyncio
async def test_pipeline_failed_hgnc_not_rerun_and_all_failed_marks_tracker_error() -> None:
    db = MagicMock()
    pipeline = AnnotationPipeline(db)
    gene = SimpleNamespace(id=1, approved_symbol="PKD1")

    seen_parallel: list[list[str]] = []

    async def fake_parallel(sources: list[str], gene_ids: list[int], force: bool) -> dict[str, Any]:
        seen_parallel.append(list(sources))
        return {s: {"error": "boom"} for s in sources}

    tracker = MagicMock()
    tracker.progress_record = SimpleNamespace(progress_metadata={})

    with (
        patch.object(pipeline, "_recover_stale_lock", return_value=False),
        patch("app.pipeline.annotation_pipeline.ProgressTracker", return_value=tracker),
        patch.object(pipeline, "_beat", AsyncMock()),
        patch.object(
            pipeline, "_get_sources_to_update", AsyncMock(return_value=["hgnc", "clinvar"])
        ),
        patch.object(pipeline, "_get_genes_to_update", AsyncMock(return_value=[gene])),
        patch.object(pipeline, "_save_checkpoint", AsyncMock()),
        patch.object(
            pipeline,
            "_update_source_with_session",
            AsyncMock(side_effect=RuntimeError("hgnc down")),
        ),
        patch.object(pipeline, "_update_sources_parallel", side_effect=fake_parallel),
        patch("app.pipeline.annotation_pipeline.SessionLocal", return_value=MagicMock()),
        patch("app.pipeline.annotation_pipeline._close_pipeline_session"),
    ):
        summary = await pipeline.run_update(strategy=UpdateStrategy.SELECTIVE)

    # hgnc was unconditionally removed after Phase 1 failure -> NOT re-run in Phase 2
    assert seen_parallel == [["clinvar"]]
    assert summary["sources_updated"] == 0
    assert len(summary["errors"]) == 2
    tracker.error.assert_called_once()
    tracker.complete.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_base_source_bypass_cache_and_aclose() -> None:
    class DummySource(BaseAnnotationSource):
        source_name = "dummy"
        display_name = "Dummy"
        version = "1.0"

        async def fetch_annotation(self, gene: Any) -> dict[str, Any] | None:
            return {"val": "fresh"}

        async def fetch_batch(self, genes: list[Any]) -> dict[int, dict[str, Any]]:
            return {}

    src = DummySource.__new__(DummySource)
    src.session = MagicMock()
    src.batch_mode = True
    src._bypass_cache = True
    src.store_annotation = MagicMock()  # type: ignore[method-assign]
    src._release_transaction = MagicMock()  # type: ignore[method-assign]

    cache = MagicMock(get=AsyncMock(return_value={"val": "stale"}), set=AsyncMock())
    gene = SimpleNamespace(id=1, approved_symbol="PKD1", hgnc_id="HGNC:9008")

    with patch("app.pipeline.sources.annotations.base.get_cache_service", return_value=cache):
        ok = await src.update_gene(gene)  # type: ignore[arg-type]

    assert ok is True
    cache.get.assert_not_awaited()
    src.store_annotation.assert_called_once()
    assert src.store_annotation.call_args.args[1] == {"val": "fresh"}

    # Test aclose closes http_client and resets to None
    mock_client = MagicMock(close=AsyncMock())
    src.http_client = mock_client  # type: ignore[assignment]
    await src.aclose()
    mock_client.close.assert_awaited_once()
    assert src.http_client is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hgnc_api_fallback_bounds_concurrency_to_5() -> None:
    src = HGNCAnnotationSource.__new__(HGNCAnnotationSource)
    src._bulk_data = {}
    src.ensure_bulk_data_loaded = AsyncMock()  # type: ignore[method-assign]

    in_flight = 0
    max_in_flight = 0

    async def fake_api(gene: Any) -> dict[str, Any]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return {"symbol": gene.approved_symbol}

    src._fetch_via_api = fake_api  # type: ignore[method-assign]
    genes = [SimpleNamespace(id=i, approved_symbol=f"G{i}") for i in range(15)]
    results = await src.fetch_batch(genes)  # type: ignore[arg-type]

    assert len(results) == 15
    assert max_in_flight <= 5


# ── 8. percentile_service.py: force bypass, allowlist, no ThreadPoolExecutor


@pytest.mark.unit
@pytest.mark.asyncio
async def test_percentile_service_force_skips_cache_and_allowlist_blocks_unknown() -> None:
    session = MagicMock()
    session.execute.return_value.fetchall.return_value = [(1, 0.25), (2, 0.75)]
    cache = MagicMock(get=AsyncMock(return_value={"1": 0.999}), set=AsyncMock())

    with patch("app.core.percentile_service.get_cache_service", return_value=cache):
        svc = PercentileService(session)

    assert not hasattr(svc, "_percentile_executor")
    await svc.cleanup()  # no-op

    session_local = MagicMock()
    session_local.return_value.__enter__.return_value = session
    with patch("app.core.percentile_service.SessionLocal", session_local):
        # Unsupported source rejected by allowlist without executing SQL
        assert svc._calculate_sync("evil; DROP TABLE genes;--", "score") == {}
        session.execute.assert_not_called()

        # force=True skips cache read and calculates from DB
        res = await svc.calculate_global_percentiles("string_ppi", "ppi_score", force=True)
    assert res == {1: 0.25, 2: 0.75}
    cache.get.assert_not_awaited()
    assert session.execute.call_count == 2  # statement timeout, query


# ── 9. kidney_assertions, clingen, pipeline_orchestrator ─────────────────


@pytest.mark.unit
def test_panel_genes_commits_read_transaction() -> None:
    db = MagicMock()
    db.query.return_value.join.return_value.filter.return_value.distinct.return_value.all.return_value = [
        ("PKD1",)
    ]
    assert _panel_genes(db) == {"PKD1"}
    db.commit.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_clingen_commits_before_csv_http_get() -> None:
    events: list[str] = []
    db = MagicMock()
    db.commit.side_effect = lambda: events.append("commit")

    resp = MagicMock()
    resp.text = (
        '"","","","","","","","","",""\n'
        * 4
        + '"GENE SYMBOL","GENE ID (HGNC)","DISEASE LABEL","DISEASE ID (MONDO)",'
        '"MOI","SOP","CLASSIFICATION","ONLINE REPORT","CLASSIFICATION DATE","GCEP"\n'
    )
    resp.raise_for_status = lambda: None

    async def fake_get(*args: Any, **kwargs: Any) -> Any:
        events.append("http_get")
        return resp

    src = ClinGenUnifiedSource.__new__(ClinGenUnifiedSource)
    src.csv_url = "https://example.org/csv"
    src.kidney_panel_names = set()
    src.db_session = db
    src.http_client = MagicMock(get=AsyncMock(side_effect=fake_get))

    with patch(
        "app.pipeline.sources.unified.clingen.load_kidney_assertion_index",
        AsyncMock(return_value=None),
    ):
        await src.fetch_raw_data()

    assert events == ["commit", "http_get"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_orchestrator_seeds_before_stage1_auto_updates() -> None:
    order: list[str] = []
    task_manager = MagicMock()

    async def fake_auto_updates() -> None:
        order.append("start_auto_updates")

    task_manager.start_auto_updates = AsyncMock(side_effect=fake_auto_updates)

    orch = PipelineOrchestrator(task_manager)

    async def fake_seed() -> None:
        order.append("seed")

    with (
        patch.object(orch, "_load_state_from_db"),
        patch.object(orch, "_ensure_initial_seeding", side_effect=fake_seed),
    ):
        await orch.start_pipeline()

    assert order == ["seed", "start_auto_updates"]


# ── 10. bulk_mixin.py: streaming delegation & atomic mtime-aware gunzip ──


@pytest.mark.unit
@pytest.mark.asyncio
async def test_bulk_mixin_download_delegates_to_streaming() -> None:
    src = BulkDataSourceMixin()
    expected = Path("/tmp/test_file.tsv")
    with patch.object(
        src, "download_bulk_file_streaming", AsyncMock(return_value=expected)
    ) as mock_stream:
        res = await src.download_bulk_file(force=True)

    assert res == expected
    mock_stream.assert_awaited_once_with(force=True)


@pytest.mark.unit
def test_gunzip_to_sibling_mtime_refresh_and_atomic_cleanup(tmp_path: Path) -> None:
    gz_path = tmp_path / "data.txt.gz"
    sibling = tmp_path / "data.txt"

    with gzip.open(gz_path, "wb") as f:
        f.write(b"v1")

    assert gunzip_to_sibling(gz_path, overwrite=False) == sibling
    assert sibling.read_bytes() == b"v1"

    # Update .gz with newer mtime -> overwrite=False still re-decompresses
    with gzip.open(gz_path, "wb") as f:
        f.write(b"v2-updated")
    future = sibling.stat().st_mtime + 10
    os.utime(gz_path, (future, future))

    assert gunzip_to_sibling(gz_path, overwrite=False) == sibling
    assert sibling.read_bytes() == b"v2-updated"

    # Corrupt .gz raises and cleans up .tmp without corrupting existing sibling
    gz_path.write_bytes(b"not a valid gzip stream")
    os.utime(gz_path, (future + 10, future + 10))
    with pytest.raises(OSError):
        gunzip_to_sibling(gz_path, overwrite=False)

    assert sibling.read_bytes() == b"v2-updated"
    assert not (tmp_path / "data.txt.tmp").exists()


# ── 11. aggregate.py: HPO dict/str, DiagnosticPanels, Literature, orphans


@pytest.mark.unit
def test_aggregate_evidence_metadata_extracts_hpo_diagnostic_panels_literature() -> None:
    records = [
        SimpleNamespace(
            source_name="HPO",
            evidence_data={
                "hpo_terms": [
                    {"id": "HP:0000077", "name": "Abnormality of the kidney"},
                    "HP:0000107",
                ]
            },
        ),
        SimpleNamespace(
            source_name="DiagnosticPanels",
            evidence_data={"panels": ["Renal Panel", "Ciliopathy Panel"]},
        ),
        SimpleNamespace(
            source_name="Literature",
            evidence_data={"publications": ["PMID:12345", "PMID:67890"]},
        ),
    ]
    agg = _aggregate_evidence_metadata(records)  # type: ignore[arg-type]
    assert agg["hpo_terms"] == ["HP:0000077", "HP:0000107"]
    assert agg["diagnostic_panels"] == ["Ciliopathy Panel", "Renal Panel"]
    assert agg["literature_refs"] == ["PMID:12345", "PMID:67890"]


@pytest.mark.integration
def test_update_all_curations_deletes_orphan_rows(db_session: Any) -> None:
    with_evidence = Gene(approved_symbol="KGTCUR1", hgnc_id="HGNC:9936701")
    orphaned = Gene(approved_symbol="KGTCUR2", hgnc_id="HGNC:9936702")
    db_session.add_all([with_evidence, orphaned])
    db_session.flush()
    db_session.add_all(
        [
            GeneEvidence(
                gene_id=with_evidence.id,
                source_name="HPO",
                evidence_data={"hpo_terms": ["HP:0000077"]},
            ),
            GeneCuration(gene_id=with_evidence.id),
            GeneCuration(gene_id=orphaned.id),
        ]
    )
    db_session.flush()

    stats = update_all_curations(db_session)

    assert stats["curations_updated"] >= 1
    assert stats["curations_deleted"] >= 1
    kept = {c.gene_id: c for c in db_session.query(GeneCuration)}
    assert kept[with_evidence.id].hpo_terms == ["HP:0000077"]
    assert orphaned.id not in kept


# ── 12. Dead/broken pipeline cleanup ─────────────────────────────────────


@pytest.mark.unit
@pytest.mark.asyncio
async def test_panelapp_follows_next_pagination_and_uses_configured_keywords() -> None:
    page1_url = "https://panelapp.genomicsengland.co.uk/api/v1/panels/"
    page2_url = "https://panelapp.genomicsengland.co.uk/api/v1/panels/?name=alport&page=2"

    async def fake_get(url: str, **kwargs: Any) -> httpx.Response:
        req = httpx.Request("GET", url)
        if url == page1_url:
            return httpx.Response(
                200,
                json={
                    "results": [{"id": 10, "name": "Alport syndrome panel"}],
                    "next": page2_url,
                },
                request=req,
            )
        if url == page2_url:
            return httpx.Response(
                200,
                json={
                    "results": [{"id": 11, "name": "Polycystic disorders panel"}],
                    "next": None,
                },
                request=req,
            )
        if "/panels/10/" in url:
            return httpx.Response(200, json={"id": 10, "name": "Alport", "genes": []}, request=req)
        return httpx.Response(200, json={"id": 11, "name": "Polycystic", "genes": []}, request=req)

    cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
    src = PanelAppUnifiedSource(
        cache_service=cache,
        http_client=MagicMock(get=AsyncMock(side_effect=fake_get)),
        retry_strategy=RetryStrategy(max_retries=0),
        regions=["UK"],
    )
    src.kidney_keywords = ["alport", "polycystic"]

    raw = await src.fetch_raw_data()
    assert {p["id"] for p in raw["UK"]} == {10, 11}
    assert src._is_kidney_related_panel({"name": "Alport syndrome", "description": ""}) is True


@pytest.mark.unit
def test_hpo_dead_methods_removed_and_monotonic_score() -> None:
    src = HPOUnifiedSource()
    assert not hasattr(src, "_fetch_phenotype_hierarchy")
    assert not hasattr(src, "_fetch_gene_associations")
    assert not hasattr(src, "fetch_disease_info")

    scores = [src._calculate_hpo_score({"hpo_terms": ["HP:1"] * n}) for n in (0, 1, 5, 10, 25, 50)]
    assert scores[0] == 0.0
    assert scores[-1] == 100.0
    assert all(a < b for a, b in zip(scores, scores[1:], strict=False))
    assert src._calculate_hpo_score({"hpo_terms": ["HP:1"] * 200}) == 100.0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_pipeline_skips_per_gene_fallback_on_dataset_load_error() -> None:
    """Dataset-level load error (e.g. Descartes 403) skips Phases 3 & 4 instead of N per-gene fails."""
    update_gene = AsyncMock(return_value=False)

    class DatasetLoadErrorSource:
        version = "1.0"
        cache_ttl_days = 90
        batch_mode = False
        _load_error: Exception | None = None

        def __init__(self, session: Any) -> None:
            self.session = session

        async def fetch_batch(self, genes: list[Any]) -> dict[int, dict[str, Any]]:
            self._load_error = RuntimeError("Descartes 403 Forbidden")
            raise self._load_error

        async def update_gene(self, gene: Any) -> bool:
            return await update_gene(gene)

        async def aclose(self) -> None:
            pass

    genes = [SimpleNamespace(id=i, approved_symbol=f"G{i}") for i in range(1, 6)]
    source_db = MagicMock()
    source_db.query.return_value.filter.return_value.all.return_value = genes
    source_db.query.return_value.filter.return_value.first.return_value = None

    pipeline = AnnotationPipeline(MagicMock())
    pipeline.sources = {"descartes": DatasetLoadErrorSource}  # type: ignore[dict-item]

    with pytest.raises(RuntimeError, match="descartes: 0/5 genes updated"):
        await pipeline._update_source_with_session(
            "descartes", [g.id for g in genes], force=True, source_db=source_db
        )

    update_gene.assert_not_awaited()


@pytest.mark.unit
def test_dead_code_removed() -> None:
    from app.core.logging.maintenance import LogMaintenance

    assert not hasattr(TaskMixin, "_run_hgnc_normalization")
    assert not Path("app/pipeline/sources/update_percentiles.py").exists()
    assert not hasattr(LogMaintenance, "_optimize_log_table_sync")
    assert not hasattr(LogMaintenance, "optimize_log_table")
    assert not hasattr(LogMaintenance(), "optimization_interval_days")
