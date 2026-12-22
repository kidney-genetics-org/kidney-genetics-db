"""Targeted regression tests for Group B audit fixes."""

import asyncio
import inspect
import math
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import DataError, IntegrityError

from app.core.exceptions import ResourceConflictError
from app.core.retry_utils import RetryableHTTPClient, RetryConfig
from app.core.security import create_access_token
from app.models.backup_job import BackupJob, BackupStatus
from app.models.system_setting import SettingCategory, SettingType, SystemSetting
from app.schemas.network import (
    GOEnrichmentRequest,
    HPOClassificationRequest,
    HPOEnrichmentRequest,
)
from app.services.backup_service import BackupService
from app.services.enrichment_service import (
    EnrichmentService,
    EnrichrError,
    EnrichrTimeoutError,
)
from app.services.network_analysis_service import NetworkAnalysisService
from app.services.settings_service import SettingsService
from app.services.zenodo_service import ZenodoService
from tests.fixtures.auth import get_or_create_user


def _auth_headers(db_session, username: str, role: str) -> dict[str, str]:
    user = get_or_create_user(db_session, username, f"{username}@example.com", "Pw-1!", role)
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


# ---------------------------------------------------------------------------
# 1. Statistics, CRUD parameterization, dead schema removal
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestStatisticsFixes:
    def test_dead_pydantic_v1_statistics_schema_deleted(self):
        schema_path = Path(__file__).resolve().parents[1] / "app" / "schemas" / "statistics.py"
        assert not schema_path.exists()

    def test_summary_endpoint_has_no_unused_db_param(self):
        from app.api.endpoints.statistics import get_statistics_summary

        sig = inspect.signature(get_statistics_summary)
        assert "db" not in sig.parameters

    @pytest.mark.asyncio
    async def test_summary_uses_single_source_genes_not_combinations(self):
        from app.api.endpoints.statistics import get_statistics_summary

        fake_overlaps = {
            "sets": [{"name": "A", "size": 10}, {"name": "B", "size": 5}],
            "intersections": [
                {"sets": ["A"], "size": 7},
                {"sets": ["B"], "size": 2},
                {"sets": ["A", "B"], "size": 3},
            ],
            "total_unique_genes": 12,
            "overlap_statistics": {
                "highest_overlap_count": 2,
                "genes_in_all_sources": 3,
                "single_source_combinations": 2,
                "single_source_genes": 9,
                "total_combinations": 3,
            },
        }
        fake_comp = {
            "evidence_quality_distribution": [
                {"tier_label": "Comprehensive Support", "gene_count": 4},
            ],
            "summary_statistics": {
                "avg_sources_per_gene": 1.25,
                "total_evidence_records": 15,
            },
        }
        seen_include_genes = []

        def fake_get_overlaps(s, **kwargs):
            seen_include_genes.append(kwargs.get("include_genes"))
            return fake_overlaps

        with (
            patch("app.api.endpoints.statistics.SessionLocal") as mock_sl,
            patch(
                "app.api.endpoints.statistics.statistics_crud.get_source_overlaps",
                side_effect=fake_get_overlaps,
            ),
            patch(
                "app.api.endpoints.statistics.statistics_crud.get_evidence_composition",
                return_value=fake_comp,
            ),
            patch(
                "app.api.endpoints.statistics.statistics_crud.get_source_distributions",
                return_value={"A": {}, "B": {}},
            ),
            patch(
                "app.api.endpoints.statistics.statistics_crud.get_pairwise_overlaps_from_view",
                return_value=[],
            ),
        ):
            mock_sl.return_value.__enter__.return_value = MagicMock()
            req = MagicMock()
            req.headers = {}
            res = MagicMock()
            out = await get_statistics_summary.__wrapped__(request=req, response=res)

        assert seen_include_genes == [False]
        assert out["data"]["coverage"]["single_source_genes"] == 9
        assert out["data"]["coverage"]["multi_source_genes"] == 3

    def test_get_source_overlaps_include_genes_false_skips_unnest_and_parameterizes_tiers(self):
        from app.crud.statistics import statistics_crud

        executed: list[tuple[str, dict]] = []

        def fake_execute(stmt, params=None):
            sql = str(stmt)
            executed.append((sql, dict(params or {})))
            res = MagicMock()
            if "SELECT DISTINCT gene_evidence.source_name" in sql:
                res.fetchall.return_value = [("ClinGen",)]
            elif "WITH gene_bitmasks" in sql:
                res.fetchall.return_value = [(1, 5)]
            else:
                res.scalar.return_value = 5
            return res

        db = MagicMock(execute=MagicMock(side_effect=fake_execute))
        out = statistics_crud.get_source_overlaps(
            db,
            hide_zero_scores=False,
            filter_tiers=["comprehensive_support"],
            include_genes=False,
        )

        assert "genes" not in out["intersections"][0]
        assert all("unnest" not in sql.lower() for sql, _ in executed)
        assert all("'comprehensive_support'" not in sql for sql, _ in executed)
        assert any(p.get("filter_tiers") == ["comprehensive_support"] for _, p in executed)

    @pytest.mark.asyncio
    async def test_unexpected_error_is_not_wrapped_as_validation_error(self):
        from app.api.endpoints.statistics import get_source_overlaps

        with patch(
            "app.api.endpoints.statistics.statistics_crud.get_source_overlaps",
            side_effect=RuntimeError("SELECT secret_table failed"),
        ):
            req = MagicMock()
            req.headers = {}
            res = MagicMock()
            with pytest.raises(RuntimeError):
                await get_source_overlaps.__wrapped__(
                    request=req,
                    response=res,
                    sources=None,
                    hide_zero_scores=True,
                    filter_tier=None,
                    detail=False,
                    db=MagicMock(),
                )


# ---------------------------------------------------------------------------
# 2. Percentile Management
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPercentileManagementFixes:
    def test_refresh_endpoint_drops_db_dependency(self):
        from app.api.endpoints.percentile_management import refresh_global_percentiles

        sig = inspect.signature(refresh_global_percentiles)
        assert "db" not in sig.parameters

    @pytest.mark.asyncio
    async def test_run_percentile_refresh_opens_and_closes_own_session(self):
        from app.api.endpoints.percentile_management import _run_percentile_refresh

        fake_db = MagicMock()
        with (
            patch(
                "app.api.endpoints.percentile_management.SessionLocal",
                return_value=fake_db,
            ),
            patch(
                "app.api.endpoints.percentile_management.update_percentiles_for_source",
                new_callable=AsyncMock,
            ) as mock_update,
        ):
            await _run_percentile_refresh("gnomad")

        mock_update.assert_awaited_once_with(fake_db, "gnomad")
        fake_db.close.assert_called_once()


# ---------------------------------------------------------------------------
# 3. Backup Service & Admin Backups
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBackupFixes:
    def test_admin_backups_dead_model_and_unused_param_removed(self):
        from app.api.endpoints import admin_backups

        assert not hasattr(admin_backups, "BackupJobResponse")
        sig = inspect.signature(admin_backups.create_backup)
        assert "background_tasks" not in sig.parameters

    def test_backup_service_no_recreate_database_method(self):
        assert not hasattr(BackupService, "_recreate_database")

    def test_missing_pg_dump_raises_runtime_error(self, tmp_path):
        service = BackupService(MagicMock())
        service.backup_dir = tmp_path
        with patch("app.services.backup_service.shutil.which", return_value=None):
            with pytest.raises(RuntimeError, match="pg_dump"):
                service._require_tool("pg_dump")

    def test_execute_pg_dump_uses_direct_binary_file_flag_and_env_password(self, tmp_path):
        service = BackupService(MagicMock())
        service.backup_dir = tmp_path
        dump_path = str(tmp_path / "b.dump")
        captured: dict = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with (
            patch("app.services.backup_service.shutil.which", return_value="/usr/bin/pg_dump"),
            patch("app.services.backup_service.subprocess.run", side_effect=fake_run),
        ):
            service._execute_pg_dump(
                file_path=dump_path,
                compression_level=0,
                include_logs=False,
                include_cache=False,
            )

        cmd = captured["cmd"]
        assert cmd[0] == "/usr/bin/pg_dump"
        assert "docker" not in cmd
        assert f"--file={dump_path}" in cmd
        assert "--compress=0" in cmd
        assert all("PGPASSWORD" not in arg for arg in cmd)
        assert "PGPASSWORD" in captured["kwargs"]["env"]
        assert captured["kwargs"]["stdout"] is subprocess.DEVNULL
        assert captured["kwargs"]["stderr"] is subprocess.PIPE

    def test_execute_pg_restore_uses_positional_file_and_clean_if_exists(self, tmp_path):
        service = BackupService(MagicMock())
        service.backup_dir = tmp_path
        dump_file = tmp_path / "b.dump"
        dump_file.write_bytes(b"PGDMP")
        captured: dict = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("app.services.backup_service.shutil.which", return_value="/usr/bin/pg_restore"),
            patch("app.services.backup_service.subprocess.run", side_effect=fake_run),
        ):
            service._execute_pg_restore(
                file_path=str(dump_file),
                parallel_jobs=4,
                drop_existing=True,
            )

        cmd = captured["cmd"]
        assert cmd[0] == "/usr/bin/pg_restore"
        assert "docker" not in cmd
        assert "--clean" in cmd and "--if-exists" in cmd
        assert "--jobs=4" in cmd
        assert cmd[-1] == str(dump_file)
        assert "stdin" not in captured["kwargs"]
        assert all("PGPASSWORD" not in arg for arg in cmd)
        assert "PGPASSWORD" in captured["kwargs"]["env"]

    @pytest.mark.asyncio
    async def test_create_backup_preserves_compression_level_zero_and_closes_db_before_dump(
        self, tmp_path
    ):
        events: list[str] = []
        db = MagicMock()
        db.commit.side_effect = lambda: events.append("db.commit")
        db.close.side_effect = lambda: events.append("db.close")
        service = BackupService(db)
        service.backup_dir = tmp_path
        recorded_jobs: list[BackupJob] = []

        def fake_add(obj):
            obj.id = 1
            recorded_jobs.append(obj)

        db.add.side_effect = fake_add

        fresh_db = MagicMock()
        fresh_db.__enter__.return_value = fresh_db
        fresh_db.get.side_effect = lambda _cls, _id: recorded_jobs[0]

        seen_args: list[tuple] = []

        def fake_dump(file_path, compression_level, include_logs, include_cache):
            events.append("pg_dump")
            seen_args.append((file_path, compression_level, include_logs, include_cache))
            assert not any(isinstance(a, BackupJob) for a in seen_args[-1])
            Path(file_path).write_bytes(b"dump")
            return subprocess.CompletedProcess([], 0, b"", b"")

        with (
            patch("app.services.backup_service.shutil.which", return_value="/usr/bin/pg_dump"),
            patch("app.services.backup_service.SessionLocal", return_value=fresh_db),
            patch.object(service, "_execute_pg_dump", side_effect=fake_dump),
            patch.object(service, "_get_database_size", return_value=100),
            patch.object(service, "_get_table_count", return_value=5),
        ):
            job = await service.create_backup(user_id=1, compression_level=0, parallel_jobs=1)

        assert job.compression_level == 0
        assert job.status == BackupStatus.COMPLETED
        assert recorded_jobs[0].compression_level == 0
        assert events.index("db.close") < events.index("pg_dump")
        fresh_db.commit.assert_called_once()
        fresh_db.refresh.assert_called_once_with(recorded_jobs[0])
        fresh_db.expunge.assert_called_once_with(recorded_jobs[0])

    @pytest.mark.asyncio
    async def test_create_backup_marks_failed_in_fresh_session(self, tmp_path):
        db = MagicMock()
        service = BackupService(db)
        service.backup_dir = tmp_path
        recorded: list[BackupJob] = []

        def fake_add(obj):
            obj.id = 7
            recorded.append(obj)

        db.add.side_effect = fake_add
        fresh_db = MagicMock()
        fresh_db.__enter__.return_value = fresh_db
        fresh_db.get.side_effect = lambda _cls, _id: recorded[0]

        with (
            patch("app.services.backup_service.shutil.which", return_value="/usr/bin/pg_dump"),
            patch("app.services.backup_service.SessionLocal", return_value=fresh_db),
            patch.object(service, "_execute_pg_dump", side_effect=RuntimeError("dump boom")),
        ):
            with pytest.raises(RuntimeError, match="dump boom"):
                await service.create_backup(user_id=1)

        assert recorded[0].status == BackupStatus.FAILED
        assert recorded[0].error_message == "dump boom"
        fresh_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_restore_backup_closes_db_before_restore_and_uses_fresh_session(self, tmp_path):
        dump_file = tmp_path / "ok.dump"
        dump_file.write_bytes(b"PGDMP")

        events: list[str] = []
        db = MagicMock()
        db.commit.side_effect = lambda: events.append("db.commit")
        db.close.side_effect = lambda: events.append("db.close")
        service = BackupService(db)
        checksum = service._calculate_checksum(dump_file)

        stored_job = BackupJob(
            id=9,
            filename="ok.dump",
            file_path=str(dump_file),
            checksum_sha256=checksum,
            parallel_jobs=2,
            status=BackupStatus.COMPLETED,
        )
        db.get.return_value = stored_job

        fresh_job = BackupJob(
            id=9,
            filename="ok.dump",
            file_path=str(dump_file),
            checksum_sha256=checksum,
            parallel_jobs=2,
            status=BackupStatus.COMPLETED,
        )
        fresh_db = MagicMock()
        fresh_db.__enter__.return_value = fresh_db
        fresh_db.get.return_value = fresh_job

        seen_args: list[tuple] = []

        def fake_restore(file_path, parallel_jobs, drop_existing):
            events.append("pg_restore")
            seen_args.append((file_path, parallel_jobs, drop_existing))
            assert not any(isinstance(a, BackupJob) for a in seen_args[-1])
            return subprocess.CompletedProcess([], 0, "", "")

        with (
            patch("app.services.backup_service.shutil.which", return_value="/usr/bin/pg_restore"),
            patch("app.services.backup_service.SessionLocal", return_value=fresh_db),
            patch.object(service, "_execute_pg_restore", side_effect=fake_restore),
        ):
            res = await service.restore_backup(
                backup_id=9,
                user_id=1,
                create_safety_backup=False,
                drop_existing=True,
                run_analyze=False,
            )

        assert res["success"] is True
        assert seen_args == [(str(dump_file), 2, True)]
        assert events.index("db.close") < events.index("pg_restore")
        assert fresh_job.status == BackupStatus.RESTORED
        fresh_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_admin_create_backup_maps_missing_tool_to_503(self, async_client, db_session):
        headers = _auth_headers(db_session, "gb_backup_admin", "admin")
        with patch("app.services.backup_service.shutil.which", return_value=None):
            res = await async_client.post("/api/admin/backups/create", json={}, headers=headers)
        assert res.status_code == 503
        assert "pg_dump" in res.text


# ---------------------------------------------------------------------------
# 4. RetryableHTTPClient.put, ZenodoService, ReleaseService, Releases API
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestZenodoAndRetryFixes:
    @pytest.mark.asyncio
    async def test_retryable_http_client_put_retries_on_503(self):
        attempts = 0

        def handler(request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(200, json={"ok": True})

        client = RetryableHTTPClient(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            RetryConfig(max_retries=2, initial_delay=0.01, max_delay=0.02, jitter=False),
        )
        try:
            resp = await client.put("https://example.test/file", content=b"abc")
            assert resp.status_code == 200
            assert attempts == 2
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_zenodo_put_file_streams_and_retries_and_handles_html_errors(self, tmp_path):
        export_file = tmp_path / "export.json"
        payload = b'{"genes": [1, 2, 3]}'
        export_file.write_bytes(payload)

        seen_bodies: list[bytes] = []

        def handler(request):
            seen_bodies.append(request.read())
            if request.method == "PUT" and len(seen_bodies) == 1:
                return httpx.Response(503, text="<html>Gateway Timeout</html>")
            if request.method == "PUT":
                return httpx.Response(201, json={"key": export_file.name})
            return httpx.Response(502, text="<html>Bad Gateway</html>")

        svc = ZenodoService(api_token="tok", sandbox=True)
        svc._client = RetryableHTTPClient(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            RetryConfig(max_retries=1, initial_delay=0.01, max_delay=0.02, jitter=False),
        )
        try:
            uploaded = await svc.upload_file("https://sandbox.zenodo.org/api/files/b", export_file)
            assert uploaded["key"] == export_file.name
            # Both attempts streamed the full body from byte 0
            assert seen_bodies == [payload, payload]

            # Non-JSON HTML error body does not raise JSONDecodeError
            with pytest.raises(ValueError, match="Bad Gateway"):
                await svc.create_deposition(
                    title="t", description="d", version="2026.1", creators=[], keywords=[]
                )
        finally:
            await svc.close()

    def test_release_export_preserves_zero_scores(self):
        from app.services.release_service import ReleaseService

        fake_row = SimpleNamespace(
            id=1,
            approved_symbol="ZERO1",
            hgnc_id="HGNC:0",
            aliases=[],
            valid_from=datetime.now(timezone.utc),
            valid_to="infinity",
            raw_score=0.0,
            percentage_score=0.0,
            evidence_tier="no_evidence",
            evidence_group="emerging_evidence",
            source_scores={},
            evidence=[],
            annotations=[],
        )
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [fake_row]
        svc = ReleaseService(db)
        with (
            patch("app.services.release_service.refresh_score_views", return_value=True),
            patch.object(svc, "_curated_by_gene", return_value=({}, {})),
        ):
            payload, count, _, _ = svc._fetch_export_payload(
                db, "2026.1", datetime.now(timezone.utc)
            )

        assert count == 1
        assert payload["genes"][0]["scores"]["raw_score"] == 0.0
        assert payload["genes"][0]["scores"]["percentage_score"] == 0.0

    @pytest.mark.asyncio
    async def test_publish_release_offloads_fetch_outside_nested_tx_and_runs_inline_inside(
        self, tmp_path
    ):
        import threading

        from app.services.release_service import ReleaseService

        main_tid = threading.get_ident()

        # Case 1: outside nested tx -> runs in worker thread with fresh SessionLocal
        db = MagicMock()
        db.in_nested_transaction.return_value = False
        release = SimpleNamespace(
            id=1,
            version="2026.5",
            status="draft",
            release_notes="",
        )
        db.get.return_value = release
        svc = ReleaseService(db)
        svc.export_dir = tmp_path

        worker_db = MagicMock()
        worker_ctx = MagicMock()
        worker_ctx.__enter__.return_value = worker_db
        seen: dict = {}

        def fake_fetch(session, version, ts):
            seen["tid"] = threading.get_ident()
            seen["session"] = session
            return ({"version": version, "gene_count": 0, "genes": []}, 0, 0, 0)

        with (
            patch("app.services.release_service.SessionLocal", return_value=worker_ctx),
            patch.object(svc, "_get_zenodo_service", return_value=None),
            patch.object(svc, "_fetch_export_payload", side_effect=fake_fetch),
        ):
            await svc.publish_release(1, user_id=1)

        assert seen["session"] is worker_db
        assert seen["tid"] != main_tid

        # Case 2: inside nested tx (test savepoint) -> runs inline on caller thread with self.db
        db2 = MagicMock()
        db2.in_nested_transaction.return_value = True
        release2 = SimpleNamespace(
            id=2,
            version="2026.6",
            status="draft",
            release_notes="",
        )
        db2.get.return_value = release2
        svc2 = ReleaseService(db2)
        svc2.export_dir = tmp_path
        seen2: dict = {}

        def fake_fetch2(session, version, ts):
            seen2["tid"] = threading.get_ident()
            seen2["session"] = session
            return ({"version": version, "gene_count": 0, "genes": []}, 0, 0, 0)

        with (
            patch("app.services.release_service.SessionLocal") as mock_sl,
            patch.object(svc2, "_get_zenodo_service", return_value=None),
            patch.object(svc2, "_fetch_export_payload", side_effect=fake_fetch2),
        ):
            await svc2.publish_release(2, user_id=1)

        assert seen2["session"] is db2
        assert seen2["tid"] == main_tid
        mock_sl.assert_not_called()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_releases_calver_numeric_order_and_missing_export_404(async_client, db_session):
    from app.models.data_release import DataRelease

    db_session.add_all(
        [
            DataRelease(
                version="2998.9",
                status="published",
                export_file_path="/nonexistent/path/2998.9.json",
                export_checksum=None,
            ),
            DataRelease(version="2998.10", status="published"),
        ]
    )
    db_session.flush()

    res = await async_client.get("/api/releases/")
    assert res.status_code == 200
    versions = [r["version"] for r in res.json()["data"]]
    assert versions.index("2998.10") < versions.index("2998.9")

    missing = await async_client.get("/api/releases/2998.9/export")
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 5. Datasources, Genes, Position Stats, Network Analysis
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestDatasourcesAndPositionStatsFixes:
    def test_datasources_rolls_back_on_query_failure(self):
        from app.api.endpoints.datasources import _get_datasources_sync

        db = MagicMock()
        call_count = 0

        def fake_execute(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            if call_count in (1, 2):
                raise RuntimeError("boom")
            res = MagicMock()
            res.fetchall.return_value = []
            res.fetchone.return_value = (0, 0, [])
            res.scalar.return_value = 0
            return res

        db.execute.side_effect = fake_execute
        db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None

        _get_datasources_sync(db)
        assert db.rollback.call_count == 2

    def test_genes_lru_cache_helper_removed(self):
        from app.api.endpoints import genes

        assert not hasattr(genes, "get_total_gene_count")

    @pytest.mark.asyncio
    async def test_position_stats_closes_db_outside_nested_tx(self):
        from app.services import position_stats_sources as pss

        db = MagicMock()
        db.in_nested_transaction.return_value = False
        fake_gene = {
            "symbol": "PKD1",
            "clinvar": {},
            "clinvar_at": None,
            "uniprot": {"accession": "P98161"},
            "uniprot_at": None,
        }
        fake_cache = MagicMock(get=AsyncMock(return_value={"status": "ready"}))
        with (
            patch.object(pss, "_load_gene", return_value=fake_gene),
            patch.object(pss, "get_cache_service", return_value=fake_cache) as mock_get_cache,
        ):
            out = await pss.get_position_statistics(db, "PKD1", 1)

        assert out == {"status": "ready"}
        db.close.assert_called_once()
        mock_get_cache.assert_called_once_with(db)

    @pytest.mark.asyncio
    async def test_enrich_go_maps_timeout_and_upstream_error_to_504_and_502(self):
        from app.api.endpoints.network_analysis import enrich_go

        body = GOEnrichmentRequest(cluster_genes=[1, 2])
        req = MagicMock()
        req.headers = {}
        res = MagicMock()

        with patch(
            "app.api.endpoints.network_analysis.enrichment_service.enrich_go_terms",
            new_callable=AsyncMock,
            side_effect=EnrichrTimeoutError("timed out"),
        ):
            with pytest.raises(HTTPException) as exc:
                await enrich_go.__wrapped__.__wrapped__(
                    request=req, response=res, body=body, db=MagicMock()
                )
            assert exc.value.status_code == 504

        with patch(
            "app.api.endpoints.network_analysis.enrichment_service.enrich_go_terms",
            new_callable=AsyncMock,
            side_effect=EnrichrError("enrichr down"),
        ):
            with pytest.raises(HTTPException) as exc:
                await enrich_go.__wrapped__.__wrapped__(
                    request=req, response=res, body=body, db=MagicMock()
                )
            assert exc.value.status_code == 502


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gene_detail_preserves_zero_score_and_list_hidden_zeros_scoped(
    async_client, db_session
):
    from sqlalchemy import text

    sym = "GBZERO1"
    gid = db_session.execute(
        text(
            "INSERT INTO genes (hgnc_id, approved_symbol, aliases) "
            "VALUES ('HGNC:GBZERO1', :s, '{}') RETURNING id"
        ),
        {"s": sym},
    ).scalar_one()
    db_session.execute(
        text(
            "INSERT INTO gene_evidence (gene_id, source_name, source_detail, evidence_data) "
            "VALUES (:g, 'ClinGen', 'test', CAST(:d AS jsonb))"
        ),
        {"g": gid, "d": '{"classifications": ["No Known Disease Relationship"]}'},
    )
    db_session.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))

    detail = await async_client.get(f"/api/genes/{sym}")
    assert detail.status_code == 200
    assert detail.json()["data"]["attributes"]["evidence_score"] == 0.0

    # Filtered list query must compute hidden_zero_scores scoped to the filter (not global)
    filtered = await async_client.get(
        "/api/genes/",
        params={"filter[search]": sym, "filter[hide_zero_scores]": "true"},
    )
    assert filtered.status_code == 200
    meta = filtered.json()["meta"]
    assert meta["total_genes"] == 1
    assert meta["hidden_zero_scores"] == 1


# ---------------------------------------------------------------------------
# 6. HybridSourceManager
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestHybridSourceManagerFixes:
    @pytest.mark.asyncio
    async def test_reuses_shared_executor_and_clears_namespaces(self):
        from app.core.database import get_thread_pool_executor
        from app.services.hybrid_source_manager import DiagnosticPanelsManager

        mgr = DiagnosticPanelsManager(MagicMock())
        assert mgr._executor is get_thread_pool_executor()

        fake_cache = MagicMock(clear_namespace=AsyncMock())
        with patch("app.services.hybrid_source_manager.get_cache_service", return_value=fake_cache):
            await mgr._invalidate_gene_caches([1, 2])

        cleared = [call.args[0] for call in fake_cache.clear_namespace.await_args_list]
        assert cleared == ["annotations", "evidence"]


# ---------------------------------------------------------------------------
# 7. EnrichmentService & Network Schemas
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestEnrichmentAndNetworkSchemaFixes:
    def test_network_request_validators_reject_non_positive_and_sort_dedupe(self):
        for cls, field in [
            (HPOEnrichmentRequest, "cluster_genes"),
            (GOEnrichmentRequest, "cluster_genes"),
            (HPOClassificationRequest, "gene_ids"),
        ]:
            with pytest.raises(PydanticValidationError):
                cls(**{field: [0, 1]})
            with pytest.raises(PydanticValidationError):
                cls(**{field: [-5, 2]})
            model = cls(**{field: [3, 1, 3, 2]})
            assert getattr(model, field) == [1, 2, 3]

        with pytest.raises(PydanticValidationError):
            HPOEnrichmentRequest(cluster_genes=[1], background_genes=[0, 2])
        req = HPOEnrichmentRequest(cluster_genes=[2, 1], background_genes=[5, 2, 5])
        assert req.background_genes == [2, 5]

    def test_enrichment_sanitizes_nan_and_inf(self):
        # Term covers the whole universe: the sample odds ratio is NaN
        out = EnrichmentService._hpo_fisher_tests({"G1"}, {"HP:0000107": {"G1", "G2"}}, 2)
        assert len(out) == 1
        assert out[0]["odds_ratio"] == 0.0
        assert not math.isnan(out[0]["odds_ratio"])
        # Every cluster gene has the term: infinite, capped for JSON
        out = EnrichmentService._hpo_fisher_tests({"G1"}, {"HP:0000107": {"G1", "G2"}}, 10)
        assert out[0]["odds_ratio"] == 1000.0

    @pytest.mark.asyncio
    async def test_go_enrichment_sanitizes_nan_and_raises_on_timeout(self):
        svc = EnrichmentService()
        svc._enrichr_min_interval = 0
        df = pd.DataFrame(
            [
                {
                    "Term": "Podocyte Development (GO:0072015)",
                    "P-value": 0.001,
                    "Adjusted P-value": 0.01,
                    "Odds Ratio": np.nan,
                    "Combined Score": np.nan,
                    "Genes": "PKD1;PKD2",
                }
            ]
        )
        fake_session = MagicMock()
        fake_session.query.return_value.filter.return_value.all.return_value = [
            SimpleNamespace(id=1, approved_symbol="PKD1")
        ]
        fake_enr = MagicMock(results=df)
        with patch.object(svc, "_run_gseapy_enrichr_safe", return_value=fake_enr):
            out = await svc.enrich_go_terms([1], fake_session)
        assert out[0]["odds_ratio"] == 0.0
        assert out[0]["combined_score"] == 0.0

        with patch(
            "app.services.enrichment_service.asyncio.wait_for", side_effect=asyncio.TimeoutError
        ):
            with pytest.raises(EnrichrTimeoutError):
                await svc.enrich_go_terms([1], fake_session, timeout_seconds=30)

    @pytest.mark.asyncio
    async def test_l2_cache_hit_loads_ontology_when_term_names_empty(self):
        svc = EnrichmentService()
        fake_cache = MagicMock(get=AsyncMock(return_value={"HP:0000107": ["G1"]}))

        async def load_ont():
            svc._term_names = {"HP:0000107": "Renal cyst"}
            return (MagicMock(), frozenset())

        with (
            patch("app.services.enrichment_service.get_cache_service", return_value=fake_cache),
            patch.object(svc, "_kidney_ontology", side_effect=load_ont) as mock_ont,
        ):
            out = await svc._get_hpo_annotations(MagicMock())

        assert out == {"HP:0000107": {"G1"}}
        mock_ont.assert_awaited_once()
        assert svc._term_names["HP:0000107"] == "Renal cyst"


# ---------------------------------------------------------------------------
# 8. Annotation Updates
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAnnotationUpdatesFixes:
    @pytest.mark.asyncio
    async def test_update_single_source_deletes_exact_cache_keys_and_closes_source(self):
        from app.api.endpoints.annotation_updates import _update_single_source

        order: list[str] = []
        fake_db = MagicMock()
        fake_db.close.side_effect = lambda: order.append("db.close")
        fake_db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
            id=42, approved_symbol="PKD1"
        )
        fake_source_cls = MagicMock()
        fake_source_cls.return_value.update_gene = AsyncMock(return_value=True)
        fake_source_cls.return_value.aclose = AsyncMock(
            side_effect=lambda: order.append("source.aclose")
        )
        fake_cache = MagicMock(delete=AsyncMock())

        with (
            patch("app.core.database.SessionLocal", return_value=fake_db),
            patch("app.core.cache_service.get_cache_service", return_value=fake_cache),
        ):
            await _update_single_source(42, "gnomad", fake_source_cls)

        deleted_keys = [c.args[0] for c in fake_cache.delete.await_args_list]
        assert deleted_keys == ["42:all", "42:gnomad", "summary:42"]
        assert order == ["source.aclose", "db.close"]

        # Also closes source before db.close when update_gene raises
        order.clear()
        fake_source_cls.return_value.update_gene = AsyncMock(side_effect=RuntimeError("net err"))
        with (
            patch("app.core.database.SessionLocal", return_value=fake_db),
            patch("app.core.cache_service.get_cache_service", return_value=fake_cache),
        ):
            await _update_single_source(42, "gnomad", fake_source_cls)

        assert order == ["source.aclose", "db.close"]
        fake_db.rollback.assert_called_once()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_annotation_updates_reset_refuses_when_running_and_bounds_days_back(
    async_client, db_session
):
    from app.models.progress import DataSourceProgress, SourceStatus

    headers = _auth_headers(db_session, "gb_ann_admin", "admin")

    # days_back bounds (ge=1, le=365); app maps RequestValidationError to HTTP 400
    bad_low = await async_client.post(
        "/api/annotations/pipeline/update-new?days_back=0", headers=headers
    )
    assert bad_low.status_code == 400
    bad_high = await async_client.post(
        "/api/annotations/pipeline/update-new?days_back=400", headers=headers
    )
    assert bad_high.status_code == 400

    # reset refuses with 409 when pipeline is running
    row = db_session.query(DataSourceProgress).filter_by(source_name="annotation_pipeline").first()
    if row is None:
        row = DataSourceProgress(source_name="annotation_pipeline")
        db_session.add(row)
    row.status = SourceStatus.running
    row.completed_at = None
    row.last_update_at = datetime.now(timezone.utc)
    db_session.flush()

    res = await async_client.delete("/api/annotations/reset", headers=headers)
    assert res.status_code == 409


# ---------------------------------------------------------------------------
# 9. Ingestion, Gene Staging, Annotation Retrieval auth & query bounds
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_auth_and_pagination_guards(async_client, db_session):
    # Unauthenticated calls must fail with 401
    for path in [
        "/api/staging/staging/stats",
        "/api/staging/normalization/stats",
        "/api/annotations/pipeline/status",
        "/api/annotations/scheduler/jobs",
    ]:
        resp = await async_client.get(path)
        assert resp.status_code == 401, path

    curator_headers = _auth_headers(db_session, "gb_curator", "curator")
    # Pagination bounds (app maps RequestValidationError to HTTP 400)
    assert (
        await async_client.get("/api/staging/normalization/logs?limit=0", headers=curator_headers)
    ).status_code == 400
    assert (
        await async_client.get(
            "/api/ingestion/DiagnosticPanels/uploads?limit=0", headers=curator_headers
        )
    ).status_code == 400
    assert (
        await async_client.get(
            "/api/ingestion/DiagnosticPanels/audit?limit=999", headers=curator_headers
        )
    ).status_code == 400
    assert (
        await async_client.get(
            "/api/ingestion/DiagnosticPanels/audit?offset=-1", headers=curator_headers
        )
    ).status_code == 400


@pytest.mark.unit
def test_gene_staging_stats_single_group_by_query():
    from app.crud.gene_staging import log_crud, staging_crud

    db_staging = MagicMock()
    db_staging.query.return_value.group_by.return_value.all.return_value = [
        ("PanelApp", "pending_review", 3),
        ("PanelApp", "approved", 2),
        ("ClinGen", "rejected", 1),
    ]
    stats = staging_crud.get_staging_stats(db_staging)
    assert stats == {
        "total_pending": 3,
        "total_approved": 2,
        "total_rejected": 1,
        "by_source": {"PanelApp": 3, "ClinGen": 0},
    }
    assert db_staging.query.call_count == 1

    db_log = MagicMock()
    db_log.query.return_value.group_by.return_value.all.return_value = [
        ("PanelApp", 10, 8),
        ("ClinGen", 5, 5),
    ]
    log_stats = log_crud.get_normalization_stats(db_log)
    assert log_stats["total_attempts"] == 15
    assert log_stats["successful_attempts"] == 13
    assert log_stats["by_source"]["PanelApp"]["success_rate"] == 80.0
    assert db_log.query.call_count == 1


# ---------------------------------------------------------------------------
# 10. Targeted Service & Curation Fixes
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTargetedServiceFixes:
    def test_gene_curator_import_commit_row_handles_conflicts_and_db_errors(self):
        from app.services.gene_curator_import import _commit_row

        db = MagicMock()
        ref = {"curation_id": "abc"}
        report: dict = {"conflicts": [], "rejected": []}

        with patch(
            "app.services.gene_curator_import._commit_unique",
            side_effect=ResourceConflictError("GDA", "dup"),
        ):
            ok = _commit_row(db, MagicMock(), "gc_reimport", MagicMock(), ref, report)
        assert ok is False
        assert len(report["conflicts"]) == 1

        with patch(
            "app.services.gene_curator_import._commit_unique",
            side_effect=IntegrityError("stmt", {}, Exception("check violated")),
        ):
            ok = _commit_row(db, MagicMock(), "gc_reimport", MagicMock(), ref, report)
        assert ok is False
        assert len(report["rejected"]) == 1
        db.rollback.assert_called_once()

        db.reset_mock()
        with patch(
            "app.services.gene_curator_import._commit_unique",
            side_effect=DataError("stmt", {}, Exception("bad value")),
        ):
            ok = _commit_row(db, MagicMock(), "gc_reimport", MagicMock(), ref, report)
        assert ok is False
        assert len(report["rejected"]) == 2
        db.rollback.assert_called_once()

    def test_network_analysis_service_honors_cache_config(self):
        svc = NetworkAnalysisService(config={"max_cached_graphs": 7, "cache_ttl_seconds": 123})
        stats = svc.get_cache_stats()
        assert stats["max_size"] == 7
        assert stats["ttl_seconds"] == 123

    @pytest.mark.asyncio
    async def test_settings_service_rejects_bool_as_number_and_masks_default_value(self):
        db = MagicMock()
        svc = SettingsService(db)

        with pytest.raises(ValueError, match="boolean"):
            svc._validate_and_convert_value(True, SettingType.NUMBER)
        with pytest.raises(ValueError, match="boolean"):
            svc._validate_and_convert_value(False, SettingType.NUMBER)

        sensitive = SystemSetting()
        sensitive.id = 1
        sensitive.key = "security.api_key"
        sensitive.value = "real-secret"
        sensitive.default_value = "default-secret"
        sensitive.value_type = SettingType.STRING
        sensitive.category = SettingCategory.SECURITY
        sensitive.description = "secret"
        sensitive.requires_restart = False
        sensitive.is_sensitive = True
        sensitive.is_readonly = False
        sensitive.updated_at = datetime.now(timezone.utc)
        sensitive.updated_by_id = None

        q = MagicMock()
        q.order_by.return_value = q
        q.limit.return_value = q
        q.offset.return_value = q
        q.all.return_value = [sensitive]
        db.query.return_value = q

        out = await svc.get_all_settings()
        assert out[0]["value"] == "***MASKED***"
        assert out[0]["default_value"] == "***MASKED***"

    def test_curation_reports_and_volunteer_applications_use_joinedload_and_for_update(self):
        from app.api.endpoints import curation_reports, volunteer_applications

        assert "joinedload(CurationReport.gene)" in inspect.getsource(curation_reports.list_reports)
        assert "joinedload(VolunteerApplication.gene)" in inspect.getsource(
            volunteer_applications.list_applications
        )
        assert ".with_for_update()" in inspect.getsource(volunteer_applications.decide_application)
