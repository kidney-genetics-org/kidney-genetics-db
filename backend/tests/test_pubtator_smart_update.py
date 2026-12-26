"""PubTator smart updates find new articles, and failed pages or genes are read again."""

import json
import uuid
from datetime import date, timedelta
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
    """Corpus in the order PubMed indexed it, by default one article per page.

    Like the real API, "date desc" sorts by publication date, which may lie months before or
    after the day an article is added. "score desc" serves the index order.
    """

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.corpus: list[tuple[str, str, date]] = []
        self.requests: list[tuple[int, str]] = []
        self.failing: set[Any] = set()  # pages, sort orders or (page, sort order)
        self.answers: dict[Any, Any] = {}  # by page or (page, sort order), instead of it
        self.per_page = 1
        self.clamps = False  # serve the last page for any page behind it
        self.unresolved: dict[str, str] = {}  # symbol -> normaliser status
        self.normalized: list[str] = []
        self.before_page: Any = None

    def add(self, *names: str, published_in_days: int | None = None) -> None:
        """Index articles; by default each is a day newer than the last, all long published."""
        for name in names:
            published = date(2000, 1, 1) + timedelta(days=len(self.corpus))
            if published_in_days is not None:
                published = date.today() + timedelta(days=published_in_days)
            self.corpus.append((f"{self.tag}{name}", self.symbol(name), published))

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
            sort = source.sort_order
            if {page, sort, (page, sort)} & self.failing:
                raise TimeoutError("provider down")
            if answer := self.answers.get(page) or self.answers.get((page, sort)):
                return answer
            ordered = self.corpus
            if source.sort_order == NEWEST_FIRST:
                ordered = sorted(
                    self.corpus, key=lambda a: (a[2], self.corpus.index(a)), reverse=True
                )
            size = self.per_page
            total_pages = -(-len(ordered) // size)
            if self.clamps:
                page = min(page, total_pages)
            return {
                "results": [
                    {
                        "pmid": pmid,
                        "score": 1.0,
                        "title": "t",
                        "date": f"{published}T00:00:00Z",
                        "text_hl": f"@GENE_{symbol} @GENE_1 @@@{symbol}@@@",
                    }
                    for pmid, symbol, published in ordered[(page - 1) * size : page * size]
                ],
                "count": len(ordered),
                "page_size": size,
                "total_pages": total_pages,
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


def _pause(session: Any) -> None:
    """What the pause endpoint does, in a session of its own."""
    with session.bind.begin() as conn:
        conn.execute(
            text("UPDATE data_source_progress SET status = 'paused' WHERE source_name = 'PubTator'")
        )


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
async def test_smart_request_finishes_an_aborted_full_run_after_the_new_articles(db):
    session, api = db
    api.add(*_names("G", 20))
    api.failing = set(range(3, 21))
    with pytest.raises(Exception, match="unavailable"):
        await api.source(session).update_data(session, None, mode="full")
    api.failing = set()
    api.requests.clear()

    await api.source(session).update_data(session, None, mode="smart")

    assert api.requests[0] == (1, NEWEST_FIRST)
    assert [page for page, sort in api.requests if sort == BY_RELEVANCE] == list(range(3, 21))
    assert _stored(session, api) == set(_names("G", 20))
    assert "interrupted_full" not in _metadata(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [range(6, 11), range(6, 31), range(1, 60)])
async def test_unreadable_pages_of_a_full_run_never_block_smart_requests(db, pages):
    session, api = db
    api.add(*_names("OLD", 40))
    await api.source(session).update_data(session, None, mode="full")
    api.failing = {(page, BY_RELEVANCE) for page in pages}
    with pytest.raises(Exception, match="unavailable"):
        await api.source(session).update_data(session, None, mode="full")

    for i in range(8):
        api.add(f"NEW{i}")
        stats = await api.source(session).update_data(session, None, mode="smart")
        assert f"NEW{i}" in _stored(session, api)
        assert stats["incomplete"] is True
        if "last_page" not in _metadata(session):
            break  # the full run got past the pages

    assert set(_names("OLD", 40)) <= _stored(session, api)  # nothing pruned
    assert "last_page" not in _metadata(session)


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
async def test_gene_that_cannot_be_stored_does_not_undo_the_others(db):
    session, api = db
    api.add("A", "BAD", "C")
    source = api.source(session)
    source.chunk_size = 3  # one batch for all three
    get_or_create = source._get_or_create_gene

    async def fail_for_one(db_session, norm_result, symbol, stats):
        if symbol == api.symbol("BAD"):
            raise RuntimeError("cannot store")
        return await get_or_create(db_session, norm_result, symbol, stats)

    source._get_or_create_gene = fail_for_one
    await source.update_data(session, None, mode="full")
    assert _stored(session, api) == {"A", "C"}


@pytest.mark.asyncio
async def test_pause_stops_after_the_current_page_and_resume_continues(db):
    session, api = db
    api.add(*_names("G", 6))
    tracker = ProgressTracker(session, "PubTator")

    api.before_page = lambda page: page != 3 or _pause(session)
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


def _missing(session: Any, api: FakePubTator) -> set[str]:
    """Names of the corpus articles that are not stored."""
    return {pmid.removeprefix(api.tag) for pmid, *_ in api.corpus} - _stored(session, api)


@pytest.mark.asyncio
async def test_new_articles_behind_known_future_dated_ones_are_found(db):
    """Year-end issues fill the first pages for months; new articles are dated before them."""
    session, api = db
    api.add(*_names("OLD", 8))
    api.add(*_names("ISSUE", 6), published_in_days=20)
    api.add(*_names("RECENT", 6), published_in_days=-60)
    await api.source(session).update_data(session, None, mode="full")
    api.add("TODAY", published_in_days=0)
    api.add("BACKFILLED", published_in_days=-300)
    api.requests.clear()

    stats = await api.source(session).update_data(session, None, mode="smart")

    assert _missing(session, api) == set()
    assert stats["incomplete"] is False and stats["warnings"] == []
    assert len(api.requests) == 14 + 3  # the look-back, then three known pages


@pytest.mark.asyncio
async def test_page_limit_inside_the_look_back_is_reported(db):
    session, api = db
    api.add(*_names("OLD", 8))
    api.add(*_names("RECENT", 6), published_in_days=-60)
    await api.source(session).update_data(session, None, mode="full")
    source = api.source(session)
    source.smart_max_pages = 4

    stats = await source.update_data(session, None, mode="smart")

    assert stats["incomplete"] is True
    assert "look-back" in stats["warnings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"results": [], "count": 8, "total_pages": 8},
        {"results": None, "count": 8, "total_pages": 8},
        {"results": [], "count": 0, "total_pages": 0},
        {"results": [], "count": 2, "total_pages": 2},
        {"detail": "internal error"},
    ],
)
async def test_page_without_articles_does_not_end_a_full_run(db, answer):
    session, api = db
    api.add(*_names("G", 8))
    await api.source(session).update_data(session, None, mode="full")
    api.answers = {4: answer}

    stats = await api.source(session).update_data(session, None, mode="full")

    assert _missing(session, api) == set()  # nothing pruned
    assert stats["incomplete"] is True
    assert stats.get("entries_deleted", 0) == 0
    assert _metadata(session)["retry_pages"][0]["pages"] == [4]


@pytest.mark.asyncio
async def test_full_run_that_read_fewer_articles_than_reported_does_not_prune(db):
    session, api = db
    api.add(*_names("G", 8))
    await api.source(session).update_data(session, None, mode="full")
    lost = api.corpus.pop()
    api.answers = {
        7: {
            "results": [{"pmid": "1", "text_hl": None}],
            "count": 30,  # says 30 articles, but serves 7 pages
            "total_pages": 7,
        }
    }

    stats = await api.source(session).update_data(session, None, mode="full")

    assert lost[0].removeprefix(api.tag) in _stored(session, api)
    assert stats["incomplete"] is True
    assert "7 of 30 articles" in stats["warnings"][0]


@pytest.mark.asyncio
async def test_full_run_ends_when_the_api_repeats_the_last_page(db):
    session, api = db
    api.add(*_names("G", 4))
    api.clamps = True

    def stop(page: int) -> None:
        assert len(api.requests) < 20, "endless run"

    api.before_page = stop

    stats = await api.source(session).update_data(session, None, mode="full")

    assert len(api.requests) == 4
    assert stats["incomplete"] is False
    assert _stored(session, api) == set(_names("G", 4))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "smart"])
async def test_resumed_run_admits_that_newer_articles_may_be_missing(db, mode):
    session, api = db
    api.add(*_names("G", 6))
    api.before_page = lambda page: page != 3 or _pause(session)
    tracker = ProgressTracker(session, "PubTator")
    await api.source(session).update_data(session, tracker, mode=mode)
    api.before_page = None
    api.add("NEW")  # on page 1 of the smart order, which the resumed run has behind it

    stats = await api.source(session).update_data(session, tracker, mode=mode)

    assert "last_page" not in _metadata(session)
    assert stats["incomplete"] is True
    assert "since the interruption" in stats["warnings"][0]


@pytest.mark.asyncio
async def test_max_pages_limits_every_full_run_to_the_same_pages(db):
    session, api = db
    api.add(*_names("G", 8))
    for _ in range(3):
        api.requests.clear()
        source = api.source(session)
        source.max_pages = 4
        stats = await source.update_data(session, None, mode="full")
        assert [page for page, _ in api.requests] == [1, 2, 3, 4]
        assert stats["incomplete"] is True


@pytest.mark.asyncio
async def test_smart_run_without_news_leaves_updated_at_alone(db):
    session, api = db
    api.add(*_names("OLD", 4))
    api.add(*_names("RECENT", 4), published_in_days=-10)
    await api.source(session).update_data(session, None, mode="full")

    def last_updated() -> Any:
        session.commit()
        return session.execute(
            text("SELECT max(updated_at) FROM gene_evidence WHERE source_name = 'PubTator'")
        ).scalar()

    before = last_updated()
    stats = await api.source(session).update_data(session, None, mode="smart")
    assert last_updated() == before
    assert stats["evidence_updated"] == 0

    api.add("NEW")
    await api.source(session).update_data(session, None, mode="smart")
    assert last_updated() > before


@pytest.mark.asyncio
async def test_failed_page_is_found_again_although_articles_were_added_during_the_run(db):
    session, api = db
    api.add(*_names("G", 12))
    api.failing = {6}
    api.before_page = lambda page: api.add("NEW0", "NEW1") if page == 10 else None
    await api.source(session).update_data(session, None, mode="smart")
    assert "G6" in _missing(session, api)
    api.failing, api.before_page = set(), None

    await api.source(session).update_data(session, None, mode="smart")

    assert _missing(session, api) == set()


@pytest.mark.asyncio
async def test_article_without_score_or_date_is_stored(db):
    session, api = db
    article = {"pmid": "1", "score": None, "date": None}
    article["text_hl"] = f"@GENE_{api.symbol('X')} @GENE_1 @@@x@@@"
    api.answers = {1: {"results": [article], "count": 1, "total_pages": 1}}

    await api.source(session).update_data(session, None, mode="smart")

    assert _stored(session, api) == {"X"}


async def _full(session: Any, api: FakePubTator) -> dict[str, Any]:
    return await api.source(session).update_data(session, None, mode="full")


@pytest.mark.asyncio
async def test_page_that_reports_a_smaller_corpus_does_not_end_a_full_run(db):
    """One backend with a partial index answers page 4 with articles, but as the last page."""
    session, api = db
    api.add(*_names("G", 8))
    await _full(session, api)
    article = {"pmid": "1", "text_hl": None}
    api.answers = {4: {"results": [article], "count": 4, "page_size": 1, "total_pages": 4}}

    stats = await _full(session, api)

    assert _missing(session, api) == set()
    assert stats["incomplete"] is True
    assert stats.get("entries_deleted", 0) == 0


@pytest.mark.asyncio
async def test_articles_withdrawn_during_a_full_run_do_not_cost_other_genes(db):
    """The rest moves up, past the page read next; the next full run settles it."""
    session, api = db
    api.per_page = 2
    api.add(*_names("G", 40))
    await _full(session, api)

    def withdraw(page: int) -> None:
        if page == 10 and len(api.corpus) == 40:
            del api.corpus[:6]

    api.before_page = withdraw
    for _ in range(3):
        try:
            stats = await _full(session, api)
        except pubtator.PubTatorUnavailableError:
            continue
        assert _missing(session, api) == set()
        if not stats["incomplete"]:
            break

    assert stats["incomplete"] is False
    assert _stored(session, api) == set(_names("G", 40)[6:])


@pytest.mark.asyncio
async def test_short_page_is_stored_but_read_again_before_any_prune(db):
    session, api = db
    api.per_page = 3
    api.add(*_names("G", 12))
    await _full(session, api)
    short = {"results": [{"pmid": "1", "text_hl": f"@GENE_{api.symbol('S')} @GENE_1 @@@S@@@"}]}
    api.answers = {(2, BY_RELEVANCE): {**short, "count": 12, "page_size": 3, "total_pages": 4}}

    stats = await _full(session, api)

    assert _missing(session, api) == set()
    assert "S" in _stored(session, api)
    assert stats["incomplete"] is True
    assert _metadata(session)["retry_pages"][0]["pages"] == [2]
    assert "last_page" not in _metadata(session)  # the run itself ended

    for _ in range(5):  # smart runs give a page up that stays short
        stats = await api.source(session).update_data(session, None, mode="smart")
    assert "retry_pages" not in _metadata(session)
    api.answers = {}
    stats = await _full(session, api)
    assert stats["incomplete"] is False
    assert "S" not in _stored(session, api)


@pytest.mark.asyncio
async def test_full_run_does_not_delete_a_large_share_of_the_genes(db):
    """An index that is too small from the first page on looks complete."""
    session, api = db
    api.add(*_names("G", 60))
    await _full(session, api)
    del api.corpus[30:]

    stats = await _full(session, api)

    assert set(_names("G", 60)) <= _stored(session, api)
    assert stats["incomplete"] is True
    assert "max_prune_share" in stats["warnings"][0]
    assert "30 of 60" in stats["warnings"][0]

    source = api.source(session)
    source.max_prune_share = 1.0  # the drop is real
    stats = await source.update_data(session, None, mode="full")

    assert stats["incomplete"] is False
    assert _stored(session, api) == set(_names("G", 30))


@pytest.mark.asyncio
@pytest.mark.parametrize("unread", ["aborted full run", "failed page"])
async def test_smart_run_does_not_filter_genes_with_articles_still_to_come(db, unread):
    session, api = db
    api.add(*_names("G", 12))
    api.corpus += [(f"{api.tag}2nd{i}", api.symbol(f"G{i}"), date(1999, 1, 1)) for i in range(12)]

    def source() -> PubTatorUnifiedSource:
        source = api.source(session)
        source.filtering_enabled, source.min_publications = True, 2
        return source

    await source().update_data(session, None, mode="full")
    assert _stored(session, api) == set(_names("G", 12))
    if unread == "aborted full run":
        api.failing = {(page, BY_RELEVANCE) for page in range(9, 25)}
        with pytest.raises(pubtator.PubTatorUnavailableError):
            await source().update_data(session, None, mode="full")
    else:
        api.failing = {(15, BY_RELEVANCE)}
        await source().update_data(session, None, mode="full")

    await source().update_data(session, None, mode="smart")

    assert _stored(session, api) == set(_names("G", 12))


@pytest.mark.asyncio
async def test_bounded_smart_run_does_not_filter_genes_it_has_not_read_to_the_end(db):
    session, api = db
    api.add("G0", "G1")
    source = api.source(session)
    source.filtering_enabled, source.min_publications, source.smart_max_pages = True, 2, 1
    await source.update_data(session, None, mode="smart")
    assert _stored(session, api) == {"G1"}


@pytest.mark.asyncio
async def test_new_genes_do_not_hide_how_many_old_ones_a_full_run_would_delete(db):
    session, api = db
    api.add(*_names("G", 60))
    await _full(session, api)
    del api.corpus[30:]
    api.add(*_names("NEW", 600))

    stats = await _full(session, api)

    assert set(_names("G", 60)) <= _stored(session, api)
    assert "30 of 60" in stats["warnings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["smart", "full"])
async def test_finished_run_shows_in_the_scores(db, mode):
    session, api = db
    api.add("A", "B")
    await api.source(session).update_data(session, None, mode=mode)
    scored = session.execute(
        text("SELECT count(*) FROM gene_scores WHERE approved_symbol IN (:a, :b)"),
        {"a": api.symbol("A"), "b": api.symbol("B")},
    ).scalar_one()
    assert scored == 2
