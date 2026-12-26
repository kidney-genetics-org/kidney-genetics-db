"""gene_scores is refreshed after evidence tasks and before release export (#367)."""

import inspect
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

from app.core import data_source_base, task_decorator
from app.pipeline.sources.unified import get_unified_source
from app.pipeline.sources.unified.panelapp import PanelAppUnifiedSource
from app.services.release_service import ReleaseService


@pytest.fixture
def no_db(monkeypatch) -> None:
    monkeypatch.setattr(task_decorator, "ProgressTracker", MagicMock())

    @contextmanager
    def fake_db():
        yield MagicMock()

    monkeypatch.setattr(task_decorator, "get_db_context", fake_db)


@pytest.mark.unit
async def test_evidence_run_counts_as_completed_only_with_fresh_scores(monkeypatch):
    """Whoever waits for ``completed`` reads the scores next."""
    order: list[str] = []
    monkeypatch.setattr(data_source_base, "refresh_score_views", lambda db: order.append("scores"))
    tracker = MagicMock()
    tracker.complete.side_effect = lambda *_: order.append("completed")
    source = PanelAppUnifiedSource(db_session=MagicMock())
    monkeypatch.setattr(source, "fetch_raw_data", AsyncMock(return_value=[1]))
    monkeypatch.setattr(source, "process_data", AsyncMock(return_value={"A": {}}))
    monkeypatch.setattr(source, "_store_genes_in_database", AsyncMock())
    monkeypatch.setattr(source, "_is_paused", lambda _tracker: False)

    await source.update_data(MagicMock(), tracker)

    assert order == ["scores", "completed"]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["PanelApp", "HPO", "PubTator", "ClinGen", "GenCC"])
def test_every_evidence_source_publishes_its_scores(name):
    """One with an update_data of its own has to do it itself."""
    update = get_unified_source(name, db_session=MagicMock()).update_data
    assert "self._publish_scores(" in inspect.getsource(inspect.unwrap(update.__func__))


@pytest.mark.unit
async def test_failed_score_refresh_is_a_warning(monkeypatch):
    monkeypatch.setattr(data_source_base, "refresh_score_views", lambda db: False)
    stats: dict = {}
    source = PanelAppUnifiedSource(db_session=MagicMock())
    await source._publish_scores(MagicMock(), None, stats)
    assert stats["warnings"] == ["gene scores could not be refreshed"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("result", "failed"),
    [
        ({"sources_updated": 3, "errors": [{"source": "gtex"}]}, False),
        ({"sources_updated": 0, "errors": [{"source": "hgnc"}]}, True),
        ({"sources_updated": [], "errors": [], "message": "No sources"}, False),
    ],
)
async def test_annotation_pipeline_fails_only_when_no_source_succeeded(
    no_db, monkeypatch, result, failed
):
    tracker = MagicMock()
    monkeypatch.setattr(task_decorator, "ProgressTracker", MagicMock(return_value=tracker))
    pipeline = MagicMock(run_update=AsyncMock(return_value=result))
    monkeypatch.setattr(
        "app.pipeline.annotation_pipeline.AnnotationPipeline", MagicMock(return_value=pipeline)
    )

    class Manager(task_decorator.TaskMixin):
        broadcast_callback = None

    await Manager()._run_annotation_pipeline()
    assert tracker.error.called is failed
    assert tracker.complete.called is not failed


@pytest.mark.integration
def test_release_export_uses_fresh_scores(db_session, tmp_path):
    gene = db_session.execute(
        text(
            "INSERT INTO genes (hgnc_id, approved_symbol, aliases) "
            "VALUES ('HGNC:W4REL', 'W4REL', '{}') RETURNING id"
        )
    ).scalar_one()
    db_session.execute(
        text(
            "INSERT INTO gene_evidence (gene_id, source_name, source_detail, evidence_data) "
            "VALUES (:g, 'ClinGen', 'w4', '{\"classifications\": [\"Definitive\"]}')"
        ),
        {"g": gene},
    )
    service = ReleaseService(db_session)
    service.export_dir = tmp_path
    path, *_ = service._export_release_sync("w4", datetime.now(timezone.utc))
    genes = {g["approved_symbol"]: g for g in json.loads(path.read_text())["genes"]}
    assert genes["W4REL"]["scores"]["source_scores"] == {"ClinGen": 1.0}


@pytest.mark.unit
async def test_already_running_annotation_pipeline_leaves_progress_alone(no_db, monkeypatch):
    tracker = MagicMock()
    monkeypatch.setattr(task_decorator, "ProgressTracker", MagicMock(return_value=tracker))
    pipeline = MagicMock(
        run_update=AsyncMock(return_value={"status": "already_running", "success": False})
    )
    monkeypatch.setattr(
        "app.pipeline.annotation_pipeline.AnnotationPipeline", MagicMock(return_value=pipeline)
    )

    class Manager(task_decorator.TaskMixin):
        broadcast_callback = None

    await Manager()._run_annotation_pipeline(resume=True)
    assert not tracker.error.called and not tracker.complete.called
    assert pipeline.run_update.await_args.kwargs["sources"] is None
