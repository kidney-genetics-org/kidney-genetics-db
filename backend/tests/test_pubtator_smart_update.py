"""PubTator smart updates find new articles, and failed pages or genes are read again."""

import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.core.progress_tracker import ProgressTracker
from app.models.gene import Gene, GeneEvidence
from app.models.gene_staging import GeneNormalizationStaging
from app.models.progress import DataSourceProgress, SourceStatus
from app.pipeline.sources.unified import pubtator
from app.pipeline.sources.unified.pubtator import PubTatorUnifiedSource

NEWEST_FIRST = "date desc"
BY_RELEVANCE = "score desc"


class FakePubTator:
    """Corpus of (pmid, symbol) in index order, served newest first or by relevance (oldest)."""

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.corpus: list[tuple[str, str]] = []
        self.requests: list[tuple[int, str]] = []
        self.failing: set[int] = set()
        self.unresolved: dict[str, str] = {}  # symbol -> normaliser status
        self.normalized: list[str] = []
        self.before_page: Any = None

    def add(self, *names: str) -> None:
        self.corpus += [(f"{self.tag}{n}", self.symbol(n)) for n in names]

    def symbol(self, name: str) -> str:
        return f"PTS{self.tag}{name}"

    def source(self, session: Any) -> PubTatorUnifiedSource:
        """One article per page; three known pages in a row end a smart run."""
        source = PubTatorUnifiedSource(db_session=session)
        source.chunk_size = 1
        source.filtering_enabled = False
        source.max_pages = None

        async def fetch_page(page: int, query: str) -> dict | None:
            session.commit()
            if self.before_page:
                self.before_page(page)
            self.requests.append((page, source.sort_order))
            if page in self.failing:
                raise TimeoutError("provider down")
            newest_first = source.sort_order == NEWEST_FIRST
            ordered = self.corpus[::-1] if newest_first else self.corpus
            return {
                "results": [
                    {
                        "pmid": pmid,
                        "score": 1.0,
                        "title": "t",
                        "text_hl": f"@GENE_{symbol} @GENE_1 @@@{symbol}@@@",
                    }
                    for pmid, symbol in ordered[page - 1 : page]
                ],
                "count": len(ordered),
                "total_pages": len(ordered),
            }

        source._fetch_page = fetch_page
        source._check_resources = lambda: True
        return source

    async def normalize(self, db: Any, symbols: list[str], source_name: str) -> dict[str, Any]:
        self.normalized += symbols
        return {
            s: {
                "status": self.unresolved.get(s, "normalized"),
                "approved_symbol": s,
                "hgnc_id": f"HGNC:{s}",
            }
            for s in symbols
        }


@pytest.fixture
def db(test_engine, monkeypatch):
    """Session on a PubTator progress row of its own, with one stored gene."""
    monkeypatch.setattr(pubtator, "PAGE_SIZE", 1, raising=False)
    session = sessionmaker(bind=test_engine)()
    api = FakePubTator(uuid.uuid4().hex[:5].upper())
    with test_engine.connect() as conn:
        saved = conn.execute(
            text("SELECT status, metadata FROM data_source_progress WHERE source_name = 'PubTator'")
        ).first()
    session.query(DataSourceProgress).filter_by(source_name="PubTator").delete()
    session.add(DataSourceProgress(source_name="PubTator", progress_metadata={}))
    gene = Gene(approved_symbol=api.symbol("SEED"), hgnc_id=f"HGNC:{api.symbol('SEED')}")
    session.add(gene)
    session.flush()
    session.add(
        GeneEvidence(gene_id=gene.id, source_name="PubTator", evidence_data={"pmids": ["seed"]})
    )
    session.commit()
    with patch("app.core.gene_normalizer.normalize_genes_batch_async", api.normalize):
        yield session, api
    session.rollback()
    session.close()
    like = {"p": f"PTS{api.tag}%"}
    with test_engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM gene_evidence WHERE gene_id IN "
                "(SELECT id FROM genes WHERE approved_symbol LIKE :p)"
            ),
            like,
        )
        conn.execute(text("DELETE FROM genes WHERE approved_symbol LIKE :p"), like)
        conn.execute(
            text("DELETE FROM gene_normalization_staging WHERE original_text LIKE :p"), like
        )
        conn.execute(text("DELETE FROM data_source_progress WHERE source_name = 'PubTator'"))
        if saved is not None:
            conn.execute(
                text(
                    "INSERT INTO data_source_progress (source_name, status, metadata) "
                    "VALUES ('PubTator', :s, CAST(:m AS jsonb))"
                ),
                {"s": saved[0], "m": json.dumps(saved[1])},
            )


def _stored(session: Any, api: FakePubTator) -> set[str]:
    session.commit()
    rows = session.execute(
        text(
            "SELECT g.approved_symbol FROM gene_evidence ge JOIN genes g ON g.id = ge.gene_id "
            "WHERE ge.source_name = 'PubTator' AND g.approved_symbol LIKE :p"
        ),
        {"p": f"PTS{api.tag}%"},
    )
    return {row[0].removeprefix(f"PTS{api.tag}") for row in rows} - {"SEED"}


def _metadata(session: Any) -> dict[str, Any]:
    session.commit()
    row = session.query(DataSourceProgress).filter_by(source_name="PubTator").one()
    session.refresh(row)
    return dict(row.progress_metadata or {})


def _set_metadata(session: Any, **metadata: Any) -> None:
    row = session.query(DataSourceProgress).filter_by(source_name="PubTator").one()
    row.progress_metadata = metadata
    session.commit()


def _names(prefix: str, n: int) -> list[str]:
    return [f"{prefix}{i}" for i in range(n)]


@pytest.mark.asyncio
async def test_second_smart_run_finds_articles_added_since_the_first(db):
    session, api = db
    api.add(*_names("OLD", 8))
    await api.source(session).update_data(session, None, mode="full")
    await api.source(session).update_data(session, None, mode="smart")
    api.add("NEW")
    api.requests.clear()

    stats = await api.source(session).update_data(session, None, mode="smart")

    assert "NEW" in _stored(session, api)
    assert api.requests == [(p, NEWEST_FIRST) for p in range(1, 5)]  # 1 new page, 3 known ones
    assert stats["incomplete"] is False
    assert "last_page" not in _metadata(session)


@pytest.mark.asyncio
async def test_smart_run_ignores_a_checkpoint_stuck_in_the_relevance_order(db):
    session, api = db
    api.add(*_names("OLD", 6), "NEW")
    _set_metadata(session, last_page=6, mode="smart", auto_update=True)

    await api.source(session).update_data(session, None, mode="smart")

    assert api.requests[0] == (1, NEWEST_FIRST)
    assert "NEW" in _stored(session, api)
    assert _metadata(session) == {"auto_update": True}  # the source config is not ours to drop


@pytest.mark.asyncio
async def test_smart_run_is_bounded_and_continues_next_time(db):
    session, api = db
    api.add(*_names("G", 5))
    first = api.source(session)
    first.smart_max_pages = 2
    stats = await first.update_data(session, None, mode="smart")

    assert _stored(session, api) == {"G4", "G3"}
    assert stats["incomplete"] is True and stats["warnings"]

    second = api.source(session)
    second.smart_max_pages = 10
    await second.update_data(session, None, mode="smart")

    assert _stored(session, api) == set(_names("G", 5))
    assert "last_page" not in _metadata(session)


@pytest.mark.asyncio
async def test_resumed_smart_run_is_not_ended_by_articles_pushed_back_meanwhile(db):
    """Five newer articles move five stored ones behind the checkpoint."""
    session, api = db
    api.add(*_names("OLD", 10))
    first = api.source(session)
    first.smart_max_pages = 5
    await first.update_data(session, None, mode="smart")
    api.add(*_names("NEW", 5))

    await api.source(session).update_data(session, None, mode="smart")

    assert set(_names("OLD", 10)) <= _stored(session, api)


@pytest.mark.asyncio
async def test_articles_without_a_resolvable_gene_do_not_keep_a_smart_run_going(db):
    session, api = db
    api.add(*_names("OLD", 10))
    await api.source(session).update_data(session, None, mode="full")
    api.add(*_names("BAD", 2))
    for name in _names("BAD", 2):
        api.unresolved[api.symbol(name)] = "requires_manual_review"
        session.add(
            GeneNormalizationStaging(
                original_text=api.symbol(name),
                source_name="PubTator",
                status="pending_review",
                normalization_log={},
            )
        )
    session.commit()
    api.requests.clear()

    stats = await api.source(session).update_data(session, None, mode="smart")

    assert [page for page, _ in api.requests] == [1, 2, 3, 4, 5]  # 2 neutral pages, 3 known
    assert stats["incomplete"] is False
    assert "retry_pages" not in _metadata(session)  # an unknown symbol is not an error


@pytest.mark.asyncio
async def test_smart_request_finishes_an_interrupted_full_run(db):
    session, api = db
    api.add(*_names("G", 6))
    api.failing = {3, 4, 5, 6, 7}
    with pytest.raises(Exception, match="unavailable"):
        await api.source(session).update_data(session, None, mode="full")
    api.failing = set()
    api.requests.clear()

    stats = await api.source(session).update_data(session, None, mode="smart")

    assert stats["mode"] == "full"
    assert api.requests[0] == (3, BY_RELEVANCE)
    assert _stored(session, api) == set(_names("G", 6))


@pytest.mark.asyncio
async def test_first_smart_run_reads_the_whole_corpus(db):
    session, api = db
    session.query(GeneEvidence).filter_by(source_name="PubTator").delete()
    session.commit()
    api.add(*_names("G", 4))
    source = api.source(session)
    source.smart_max_pages = 2

    await source.update_data(session, None, mode="smart")

    assert _stored(session, api) == set(_names("G", 4))


@pytest.mark.asyncio
async def test_outage_stops_the_run_and_keeps_the_last_stored_page(db):
    session, api = db
    api.add(*_names("G", 40))
    api.failing = set(range(3, 41))
    tracker = ProgressTracker(session, "PubTator")

    with pytest.raises(Exception, match="unavailable"):
        await api.source(session).update_data(session, tracker, mode="full")

    assert [page for page, _ in api.requests] == [1, 2, 3, 4, 5, 6, 7]
    assert _metadata(session)["last_page"] == 2
    row = session.query(DataSourceProgress).filter_by(source_name="PubTator").one()
    assert row.status == SourceStatus.failed

    api.failing = set()
    await api.source(session).update_data(session, tracker, mode="full")
    assert _stored(session, api) == set(_names("G", 40))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "smart"])
async def test_isolated_failed_page_is_reported_and_read_by_the_next_run(db, mode):
    session, api = db
    api.add(*_names("G", 6))
    api.failing = {3}
    tracker = ProgressTracker(session, "PubTator")

    stats = await api.source(session).update_data(session, tracker, mode=mode)

    missing = {"full": "G2", "smart": "G3"}[mode]
    assert _stored(session, api) == set(_names("G", 6)) - {missing}
    assert stats["incomplete"] is True
    row = session.query(DataSourceProgress).filter_by(source_name="PubTator").one()
    assert "incomplete" in row.error_message
    assert "WARNING" in row.current_operation

    # Two newer articles move the unread one to a later page of the same order
    api.add("NEW0", "NEW1")
    api.failing = set()
    stats = await api.source(session).update_data(session, tracker, mode="smart")

    assert missing in _stored(session, api)
    assert stats["incomplete"] is False
    assert "retry_pages" not in _metadata(session)


@pytest.mark.asyncio
async def test_pages_that_never_load_do_not_block_smart_runs(db):
    session, api = db
    api.add(*_names("OLD", 12))
    api.failing = {5, 7, 9}
    await api.source(session).update_data(session, None, mode="full")

    for i in range(5):
        api.add(f"NEW{i}")
        await api.source(session).update_data(session, None, mode="smart")
        assert f"NEW{i}" in _stored(session, api)

    assert "retry_pages" not in _metadata(session)  # given up


@pytest.mark.asyncio
async def test_article_is_read_again_after_a_transient_gene_lookup_failure(db):
    session, api = db
    api.add(*_names("OLD", 5), "NEW")
    api.unresolved[api.symbol("NEW")] = "error"
    stats = await api.source(session).update_data(session, None, mode="full")
    assert "NEW" not in _stored(session, api)
    assert stats["incomplete"] is True

    api.unresolved.clear()
    api.add(*_names("LATER", 6))  # the article is far behind the first known pages now
    await api.source(session).update_data(session, None, mode="smart")

    assert "NEW" in _stored(session, api)
    assert "retry_pages" not in _metadata(session)


@pytest.mark.asyncio
async def test_pause_stops_after_the_current_page_and_resume_continues(db, test_engine):
    session, api = db
    api.add(*_names("G", 6))
    tracker = ProgressTracker(session, "PubTator")

    def pause_at_page_3(page: int) -> None:
        if page == 3:
            with test_engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE data_source_progress SET status = 'paused' "
                        "WHERE source_name = 'PubTator'"
                    )
                )

    api.before_page = pause_at_page_3
    stats = await api.source(session).update_data(session, tracker, mode="full")

    assert stats["status"] == "paused"
    assert [page for page, _ in api.requests] == [1, 2, 3]
    assert _metadata(session)["last_page"] == 3
    row = session.query(DataSourceProgress).filter_by(source_name="PubTator").one()
    assert row.status == SourceStatus.paused

    api.before_page = None
    api.requests.clear()
    await api.source(session).update_data(session, tracker, mode="smart")

    assert api.requests[0] == (4, BY_RELEVANCE)
    assert _stored(session, api) == set(_names("G", 6))
    session.refresh(row)
    assert row.status == SourceStatus.completed


def test_dates_out_of_order_show_that_the_sort_was_ignored():
    def page(*dates: str) -> list[dict[str, Any]]:
        return [{"date": d} for d in dates]

    newest_first = PubTatorUnifiedSource._newest_first
    assert newest_first(page("2026-03-01T00:00:00Z", "2026-02-01T00:00:00Z"))
    assert not newest_first(page("2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"))
    assert newest_first(page("Mar 2026", "Apr 2026"))  # unknown format proves nothing
