"""Runs of an evidence source: pause, incomplete gene lists, and one evidence row per gene."""

import asyncio
import threading
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.core.hpo.annotations import HPOAnnotations
from app.core.progress_tracker import ProgressTracker
from app.models.gene import Gene, GeneEvidence
from app.models.progress import DataSourceProgress, SourceStatus
from app.pipeline.sources.unified.clingen import ClinGenUnifiedSource
from app.pipeline.sources.unified.gencc import GenCCUnifiedSource
from app.pipeline.sources.unified.panelapp import PanelAppUnifiedSource


@pytest.fixture
def db(test_engine):
    """Session and a symbol prefix; committed rows of the prefix are removed afterwards."""
    session = sessionmaker(bind=test_engine)()
    prefix = f"ESR{uuid.uuid4().hex[:5].upper()}"
    with test_engine.connect() as conn:
        sources = {r[0] for r in conn.execute(text("SELECT source_name FROM data_source_progress"))}

    async def normalize(db_: Any, symbols: list[str], source_name: str) -> dict[str, Any]:
        return {
            s: {"status": "normalized", "approved_symbol": s, "hgnc_id": f"HGNC:{s}"}
            for s in symbols
        }

    with patch("app.core.gene_normalizer.normalize_genes_batch_async", normalize):
        yield session, prefix
    session.rollback()
    session.close()
    with test_engine.begin() as conn:
        like = {"p": f"{prefix}%"}
        conn.execute(
            text(
                "DELETE FROM gene_evidence WHERE gene_id IN "
                "(SELECT id FROM genes WHERE approved_symbol LIKE :p)"
            ),
            like,
        )
        conn.execute(text("DELETE FROM genes WHERE approved_symbol LIKE :p"), like)
        conn.execute(
            text("DELETE FROM data_source_progress WHERE NOT source_name = ANY(:known)"),
            {"known": sorted(sources)},
        )


def _gene(session: Any, symbol: str, source_name: str | None = None) -> Gene:
    gene = Gene(approved_symbol=symbol, hgnc_id=f"HGNC:{symbol}")
    session.add(gene)
    session.flush()
    if source_name:
        session.add(GeneEvidence(gene_id=gene.id, source_name=source_name, evidence_data={}))
    session.commit()
    return gene


def _sources_of(session: Any, gene_id: int) -> list[str]:
    session.commit()
    return [
        row[0]
        for row in session.query(GeneEvidence.source_name).filter(GeneEvidence.gene_id == gene_id)
    ]


def _pause(test_engine: Any, source_name: str) -> None:
    """What the pause endpoint does: write the status in a session of its own."""
    with test_engine.begin() as conn:
        conn.execute(
            text("UPDATE data_source_progress SET status = 'paused' WHERE source_name = :s"),
            {"s": source_name},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("source_class", [GenCCUnifiedSource, ClinGenUnifiedSource])
async def test_full_run_without_the_kidney_index_keeps_unmatched_genes_and_warns(db, source_class):
    session, prefix = db
    source = source_class(db_session=session)
    ontology_only = _gene(session, f"{prefix}AGXT", source.source_name)
    source.kidney_index = None  # the index could not be loaded
    source.fetch_raw_data = AsyncMock(return_value=[])
    source.process_data = AsyncMock(return_value={f"{prefix}KW": {"classifications": []}})
    tracker = ProgressTracker(session, source.source_name)

    stats = await source.update_data(session, tracker, mode="full")

    assert _sources_of(session, ontology_only.id) == [source.source_name]
    assert "index unavailable" in stats["warnings"][0]
    row = session.query(DataSourceProgress).filter_by(source_name=source.source_name).one()
    assert row.status == SourceStatus.completed
    assert "index unavailable" in row.error_message
    assert "index unavailable" in row.current_operation


@pytest.mark.asyncio
async def test_pause_during_the_fetch_stops_panelapp_before_anything_is_stored(db, test_engine):
    session, prefix = db
    source = PanelAppUnifiedSource(db_session=session)
    kept = _gene(session, f"{prefix}KEPT", "PanelApp")
    source.cache_service = None
    urls: list[str] = []

    async def get(url: str, **kwargs: Any) -> Any:
        session.commit()
        urls.append(url)
        _pause(test_engine, "PanelApp")
        return httpx.Response(
            200,
            json={"results": [], "next": "https://example.org/page2"},
            request=httpx.Request("GET", url),
        )

    source.http_client = SimpleNamespace(get=get)
    tracker = ProgressTracker(session, "PanelApp")

    stats = await source.update_data(session, tracker, mode="full")

    assert stats["status"] == "paused"
    assert len(urls) == 1
    assert _sources_of(session, kept.id) == ["PanelApp"]
    row = session.query(DataSourceProgress).filter_by(source_name="PanelApp").one()
    session.refresh(row)
    assert row.status == SourceStatus.paused


@pytest.mark.asyncio
async def test_pause_while_storing_ends_after_the_batch_and_a_restart_finishes(db, test_engine):
    session, prefix = db
    source = PanelAppUnifiedSource(db_session=session)
    symbols = [f"{prefix}G{i:03}" for i in range(250)]
    source.fetch_raw_data = AsyncMock(return_value={})
    source.process_data = AsyncMock(return_value={s: {"panels": []} for s in symbols})
    create = source._create_or_update_evidence

    async def create_then_pause(*args: Any) -> None:
        await create(*args)
        if args[1].approved_symbol == symbols[0]:
            _pause(test_engine, "PanelApp")

    source._create_or_update_evidence = create_then_pause
    tracker = ProgressTracker(session, "PanelApp")

    def stored() -> int:
        session.commit()
        return (
            session.query(GeneEvidence).join(Gene).filter(Gene.approved_symbol.in_(symbols)).count()
        )

    stats = await source.update_data(session, tracker, mode="full")
    assert stats["status"] == "paused"
    assert 0 < stored() < len(symbols)

    source._create_or_update_evidence = create
    stats = await source.update_data(session, tracker, mode="full")
    assert "status" not in stats
    assert stored() == len(symbols)


@pytest.mark.asyncio
async def test_pause_between_hpo_annotation_batches_stops_the_requests():
    class Paused(Exception):
        pass

    annotations = HPOAnnotations(cache_service=None, http_client=None)
    annotations.get_term_annotations = AsyncMock(return_value=None)

    def check_paused() -> None:
        if annotations.get_term_annotations.await_count:
            raise Paused

    with pytest.raises(Paused):
        await annotations.batch_get_annotations(
            ["HP:1", "HP:2", "HP:3"], batch_size=1, delay=0, check_paused=check_paused
        )
    assert annotations.get_term_annotations.await_count == 1


def _stats() -> dict[str, int]:
    return {"evidence_created": 0, "evidence_updated": 0, "errors": 0}


def test_overlapping_runs_of_a_source_leave_one_row_per_gene(db, test_engine):
    """The second writer waits for the first one's commit and then updates its row."""
    session, prefix = db
    gene_id = _gene(session, f"{prefix}RACE").id
    other = sessionmaker(bind=test_engine)()
    results = [_stats(), _stats()]

    def write(db_: Any, version: int, stats: dict[str, int]) -> None:
        source = PanelAppUnifiedSource(db_session=db_)
        source._get_source_detail = lambda data: f"version {data['v']}"
        asyncio.run(
            source._create_or_update_evidence(db_, db_.get(Gene, gene_id), {"v": version}, stats)
        )

    def second_writer() -> None:
        write(other, 2, results[1])
        other.commit()

    write(session, 1, results[0])
    thread = threading.Thread(target=second_writer)
    thread.start()
    thread.join(timeout=1)
    session.commit()
    thread.join(timeout=20)
    other.close()

    rows = session.query(GeneEvidence).filter_by(gene_id=gene_id).all()
    assert [(r.source_detail, r.evidence_data) for r in rows] == [("version 2", {"v": 2})]
    assert results == [
        {"evidence_created": 1, "evidence_updated": 0, "errors": 0},
        {"evidence_created": 0, "evidence_updated": 1, "errors": 0},
    ]


@pytest.mark.asyncio
async def test_insert_that_hits_the_unique_constraint_becomes_an_update(db):
    """A writer without the lock (a manual import, say) inserted the row in between."""
    session, prefix = db
    gene = _gene(session, f"{prefix}LATE")
    source = PanelAppUnifiedSource(db_session=session)
    source._get_source_detail = lambda data: "detail"
    await source._create_or_update_evidence(session, gene, {"v": 1}, _stats())
    session.commit()
    find = source._find_evidence
    calls: list[int] = []

    def find_nothing_first(*args: Any) -> Any:
        calls.append(1)
        return None if len(calls) == 1 else find(*args)

    source._find_evidence = find_nothing_first
    stats = _stats()

    await source._create_or_update_evidence(session, gene, {"v": 2}, stats)
    session.commit()

    assert stats == {"evidence_created": 0, "evidence_updated": 1, "errors": 0}
    row = session.query(GeneEvidence).filter_by(gene_id=gene.id).one()
    assert row.evidence_data == {"v": 2}
