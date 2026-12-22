"""Tests for PipelineOrchestrator stage management."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.pipeline_orchestrator import PipelineOrchestrator, PipelineStage


@pytest.mark.unit
class TestPipelineStages:
    """Verify stage transitions and dependency enforcement."""

    def test_initial_stage_is_idle(self):
        orch = PipelineOrchestrator.__new__(PipelineOrchestrator)
        orch._current_stage = PipelineStage.IDLE
        assert orch._current_stage == PipelineStage.IDLE

    def test_stages_have_correct_order(self):
        assert PipelineStage.IDLE.value == 0
        assert PipelineStage.EVIDENCE.value == 1
        assert PipelineStage.ANNOTATIONS.value == 2
        assert PipelineStage.AGGREGATION.value == 3
        assert PipelineStage.COMPLETE.value == 4

    def test_evidence_sources_list(self):
        orch = PipelineOrchestrator.__new__(PipelineOrchestrator)
        orch.EVIDENCE_SOURCES = [
            "PanelApp",
            "PubTator",
            "ClinGen",
            "GenCC",
            "HPO",
        ]
        assert len(orch.EVIDENCE_SOURCES) == 5
        assert "PanelApp" in orch.EVIDENCE_SOURCES


@pytest.mark.unit
class TestSourceCompletion:
    """Verify source completion tracking."""

    def test_mark_source_completed(self):
        orch = PipelineOrchestrator.__new__(PipelineOrchestrator)
        orch._completed_sources = set()
        orch._failed_sources = set()
        orch.EVIDENCE_SOURCES = ["PanelApp", "ClinGen"]
        orch._current_stage = PipelineStage.EVIDENCE

        orch._completed_sources.add("PanelApp")
        assert "PanelApp" in orch._completed_sources

    def test_all_evidence_done_when_all_completed_or_failed(self):
        orch = PipelineOrchestrator.__new__(PipelineOrchestrator)
        orch.EVIDENCE_SOURCES = ["PanelApp", "ClinGen", "GenCC"]
        orch._completed_sources = {"PanelApp", "ClinGen"}
        orch._failed_sources = {"GenCC"}

        all_done = (orch._completed_sources | orch._failed_sources) >= set(orch.EVIDENCE_SOURCES)
        assert all_done is True


class TestRetriedSources:
    """Annotations wait for every source that runs, whatever its earlier result was."""

    @pytest.fixture
    def orchestrator(self, monkeypatch):
        orch = PipelineOrchestrator(MagicMock(start_auto_updates=AsyncMock()))
        monkeypatch.setattr(orch, "_ensure_initial_seeding", AsyncMock())
        monkeypatch.setattr(orch, "_seed_and_annotate", AsyncMock())
        return orch

    async def test_source_failed_in_an_earlier_run_is_waited_for(self, orchestrator, monkeypatch):
        def load_state():
            orchestrator._completed_sources.update({"PanelApp", "ClinGen", "GenCC"})
            orchestrator._failed_sources.add("PubTator")

        monkeypatch.setattr(orchestrator, "_load_state_from_db", load_state)
        await orchestrator.start_pipeline()  # restarts PubTator (failed) and HPO (idle)

        await orchestrator.on_source_completed("HPO")
        assert orchestrator.current_stage == PipelineStage.EVIDENCE
        await orchestrator.on_source_completed("PubTator")
        assert orchestrator.current_stage == PipelineStage.ANNOTATIONS

    async def test_source_retried_by_an_admin_is_waited_for(self, orchestrator):
        orchestrator._current_stage = PipelineStage.EVIDENCE
        for name in ("PanelApp", "ClinGen", "GenCC"):
            await orchestrator.on_source_completed(name)
        await orchestrator.on_source_completed("PubTator", success=False)
        orchestrator.on_source_started("PubTator")

        await orchestrator.on_source_completed("HPO")
        assert orchestrator.current_stage == PipelineStage.EVIDENCE
        await orchestrator.on_source_completed("PubTator")
        assert orchestrator.current_stage == PipelineStage.ANNOTATIONS

    async def test_other_tasks_do_not_count_as_evidence(self, orchestrator):
        orchestrator._current_stage = PipelineStage.EVIDENCE
        await orchestrator.on_source_completed("annotation_pipeline")
        for name in orchestrator.EVIDENCE_SOURCES:
            await orchestrator.on_source_completed(name, success=False)
        orchestrator._seed_and_annotate.assert_not_called()
