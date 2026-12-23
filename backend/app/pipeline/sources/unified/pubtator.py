"""
Unified PubTator data source implementation with streaming architecture.

This module implements stream-processing for unlimited results with constant memory usage,
proper evidence merging to prevent data loss, and checkpoint-based resume capability.
"""

import asyncio
import hashlib
import re
import sys
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.data_source_base import SourcePausedError
from app.core.datasource_config import get_source_parameter
from app.core.gene_normalizer import clean_gene_text, is_likely_gene_symbol
from app.core.logging import get_logger
from app.core.retry_utils import RetryConfig, SimpleRateLimiter, retry_with_backoff
from app.models.gene import GeneEvidence
from app.models.progress import DataSourceProgress
from app.pipeline.sources.unified.base import UnifiedDataSource
from app.pipeline.sources.unified.filtering_utils import (
    apply_database_filter,
    validate_threshold_config,
)

if TYPE_CHECKING:
    from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)

# Full runs read the whole corpus by relevance. Smart runs read the newest publication dates first
# and stop at known articles, but the date is no index date: journals date articles months ahead
# (year-end issues fill the first pages) and PubMed adds articles long after they were published.
# So known articles end a smart run only behind smart_update.lookback_days. Articles added to
# PubMed even later are only found by a full run, which is still needed from time to time.
SORT_BY_MODE = {"full": "score desc", "smart": "date desc"}

# State of an unfinished run in the shared progress metadata
RUN_KEYS = frozenset(
    {
        "last_page",  # last page that is stored; a finished run leaves none
        "mode",
        "sort",
        "count",  # articles in the corpus
        "start_count",  # and when the run began
        "articles_read",
        "aborts",  # runs in a row that ended because pages could not be read
        "run_started_at",
        "dirty",
        "updated_at",
    }
)
# Counters that add up when one request runs two scans
SUMMED_STATS = (
    "processed_articles",
    "processed_genes",
    "genes_processed",
    "genes_created",
    "genes_updated",
    "evidence_created",
    "evidence_updated",
    "errors",
)
# Everything this source owns there; startup keeps the source config beside it
CHECKPOINT_KEYS = RUN_KEYS | {"query_hash", "retry_pages", "interrupted_full"}

PAGE_SIZE = 10  # articles per page, fixed by the API

# Runs that try to repair the same failed pages before giving up until the next full run
MAX_RETRY_ATTEMPTS = 5
# After this many aborted runs the unreadable pages are left for a retry and the next run goes on
MAX_ABORTS = 3
# A full run may always delete this many genes, whatever max_prune_share says
MIN_PRUNE_ROWS = 20


class PubTatorUnavailableError(Exception):
    """Too many pages in a row could not be fetched: stop instead of skipping the corpus."""


class PubTatorUnifiedSource(UnifiedDataSource):
    """
    Unified PubTator client with streaming architecture.

    Key improvements:
    - Stream processing (constant memory usage)
    - Proper evidence merging (no data loss)
    - Checkpoint-based resume capability
    - Uses existing infrastructure (CachedHttpClient, retry logic)
    - Minimum publication filtering for quality control

    Publication Filtering:
    - Genes must have >= min_publications (default: 3) to be included
    - Filters out low-confidence genes with insufficient evidence
    - Reduces noise from single-publication mentions
    """

    @property
    def source_name(self) -> str:
        return "PubTator"

    @property
    def namespace(self) -> str:
        return "pubtator"

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize PubTator client with streaming capabilities."""
        super().__init__(cache_service, http_client, db_session, **kwargs)

        # Configuration from datasource config
        self.base_url = get_source_parameter(
            "PubTator", "api_url", "https://www.ncbi.nlm.nih.gov/research/pubtator-api"
        )
        self.kidney_query = get_source_parameter(
            "PubTator",
            "search_query",
            '("kidney disease" OR "renal disease") AND (gene OR syndrome) AND (variant OR mutation)',
        )
        self.max_pages = get_source_parameter("PubTator", "max_pages", None)  # None = unlimited

        # Load filtering configuration with validation
        raw_threshold = get_source_parameter("PubTator", "min_publications", 3)
        self.min_publications = validate_threshold_config(
            raw_threshold, "publications", self.source_name
        )
        self.filtering_enabled = get_source_parameter("PubTator", "min_publications_enabled", True)
        self.filter_after_complete = get_source_parameter("PubTator", "filter_after_complete", True)

        # Rate limiting - CRITICAL for API compliance
        self.rate_limiter = SimpleRateLimiter(
            requests_per_second=get_source_parameter("PubTator", "requests_per_second", 3.0)
        )

        # Bounds of a smart run, which never needs the whole corpus
        smart = get_source_parameter("PubTator", "smart_update", None) or {}
        self.smart_max_pages: int | None = smart.get("max_pages", 500)
        self.duplicate_threshold = float(smart.get("duplicate_threshold", 0.9))
        self.lookback_days = int(smart.get("lookback_days", 365))
        self.consecutive_duplicate_pages = int(smart.get("consecutive_pages", 3))
        self.max_consecutive_failures = int(
            get_source_parameter("PubTator", "max_consecutive_failed_pages", 5)
        )

        self.max_prune_share = float(get_source_parameter("PubTator", "max_prune_share", 0.2))

        # Run state, set by _start_run
        self.sort_order = SORT_BY_MODE["full"]
        self._run_started_at: datetime | None = None  # full runs only (#291)
        self._run_dirty = False
        self._article_count = 0  # corpus size the API reported last
        self._start_count = 0  # and first in this scan
        self._resumed_count = 0  # and when the resumed run stopped
        self._run_start_count = 0  # and when that run began
        self._page_count = 0
        self._articles_read = 0
        self._articles_stored = 0  # those of them up to the last stored page
        self._aborts = 0  # aborted runs before this one
        self._consecutive_failures = 0
        self._gaps: list[str] = []  # why this scan may have missed articles
        self._scan_finished = False
        # Unfinished full run waiting while a smart run reads the new articles
        self._interrupted_full: dict[str, Any] | None = None
        self._failed_pages: set[int] = set()  # of this run, under self.sort_order
        # Pages earlier runs could not read or store: {sort, count, pages, attempts}
        self._retry_pages: list[dict[str, Any]] = []
        # Load optimized chunk configuration
        self.chunk_size = get_source_parameter("PubTator", "chunk_size", 300)  # Reduced from 1000
        self.transaction_size = get_source_parameter(
            "PubTator", "transaction_size", 1000
        )  # Reduced from 5000

        # PubTator3 search API URL (different from the older pubtator-api)
        self.search_api_url = get_source_parameter(
            "PubTator",
            "search_api_url",
            "https://www.ncbi.nlm.nih.gov/research/pubtator3-api",
        )

        logger.sync_info(
            f"{self.source_name} initialized with rate limiting and filtering",
            max_pages="ALL" if self.max_pages is None else str(self.max_pages),
            rate_limit_req_per_sec=get_source_parameter("PubTator", "requests_per_second", 3.0),
            min_publications=self.min_publications,
            filtering_enabled=self.filtering_enabled,
            filter_after_complete=self.filter_after_complete,
            chunk_size=self.chunk_size,
            transaction_size=self.transaction_size,
        )

    def _get_default_ttl(self) -> int:
        """Get default TTL for PubTator data."""
        return int(get_source_parameter("PubTator", "cache_ttl", 604800))  # 7 days

    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> dict[str, Any]:
        """
        Stream-process PubTator data directly to database.

        Returns the stats for compatibility with the base class.
        """
        logger.sync_info("Starting PubTator stream processing", mode=mode)

        # Stream-process all data
        stats = await self._stream_process_pubtator(self.kidney_query, tracker, mode)

        # Return stats wrapped for compatibility
        # The base class expects genes_found to be populated
        return {
            "stats": stats,
            "genes_found": stats.get("genes_processed", 0),
            "mode": mode,
            "processed_articles": stats.get("processed_articles", 0),
            "processed_genes": stats.get("genes_processed", 0),
            "fetch_date": datetime.now(timezone.utc).isoformat(),
        }

    async def process_data(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        """
        No processing needed - data already processed during streaming.
        This method just returns empty dict as data is already in database.
        """
        return {}  # Already processed during fetch

    async def update_data(
        self, db: Session, tracker: "ProgressTracker | None", mode: str = "smart"
    ) -> dict[str, Any]:
        """
        Override base class to handle PubTator's streaming architecture.

        Uses paginated keyword search to find all kidney disease gene
        publications, then extracts gene mentions from results.
        """
        stats = self._initialize_stats()
        prev_db_session = self.db_session
        if self.db_session is None:
            self.db_session = db

        try:
            if tracker:
                tracker.start(f"Starting {self.source_name} update")
            logger.sync_info("Starting data update", source_name=self.source_name)

            if tracker:
                tracker.update(operation="Streaming and processing PubTator data")
            stream_stats = await self._stream_process_pubtator(self.kidney_query, tracker, mode)

            # Merge stats
            stats.update(stream_stats)
            stats["data_fetched"] = True
            stats["genes_found"] = stream_stats.get("processed_genes", 0)
            stats["completed_at"] = datetime.now(timezone.utc).isoformat()
            stats["duration"] = (
                datetime.fromisoformat(stats["completed_at"])
                - datetime.fromisoformat(stats["started_at"])
            ).total_seconds()

            # Get the actual total counts from the database
            try:
                result = db.execute(
                    text("""
                        SELECT
                            COUNT(DISTINCT gene_id) as total_genes,
                            COUNT(*) as total_evidence
                        FROM gene_evidence
                        WHERE source_name = :source_name
                    """),
                    {"source_name": self.source_name},
                ).fetchone()
                total_genes = result[0] if result else 0
                total_evidence = result[1] if result else 0
            except Exception:
                db.rollback()
                total_genes = stats.get("genes_found", 0)
                total_evidence = stats.get("evidence_created", 0)

            logger.sync_info(
                "Data update completed",
                source_name=self.source_name,
                total_genes=total_genes,
                total_evidence=total_evidence,
                genes_created=stats.get("genes_created", 0),
                evidence_created=stats.get("evidence_created", 0),
            )

            await self._publish_scores(db, tracker, stats)
            if tracker:
                # Push final stats to tracker before completing
                tracker.update(
                    items_added=stats.get("evidence_created", 0),
                    items_updated=stats.get("evidence_updated", 0),
                    items_failed=stats.get("errors", 0),
                    force=True,
                )
                self._complete(
                    tracker,
                    stats,
                    f"{self.source_name}: {total_genes} genes, {total_evidence} evidence "
                    f"(+{stats.get('genes_created', 0)} new genes, +{stats.get('evidence_created', 0)} new evidence)",
                )

            return stats

        except SourcePausedError:
            return self._paused_result(tracker, stats)

        except Exception as e:
            logger.sync_error(
                "Data update failed", source_name=self.source_name, error_detail=str(e)
            )
            if tracker:
                tracker.error(str(e))
            stats["error"] = str(e)
            stats["completed_at"] = datetime.now(timezone.utc).isoformat()
            raise
        finally:
            self.db_session = prev_db_session

    @retry_with_backoff(
        config=RetryConfig(
            max_retries=5,
            initial_delay=1.0,
            max_delay=60.0,
            retry_on_status_codes=(429, 500, 502, 503, 504),
            # Add retry for connection errors
            retry_on_exceptions=(
                httpx.HTTPStatusError,
                httpx.RequestError,
                httpx.TimeoutException,
                httpx.RemoteProtocolError,  # This catches "Server disconnected" errors
                asyncio.TimeoutError,
                ConnectionError,
                TimeoutError,
            ),
        )
    )
    async def _fetch_page(self, page: int, query: str) -> dict | None:
        """
        Fetch a single page using CachedHttpClient with rate limiting.

        The client automatically handles:
        - Database fallback caching
        - Circuit breakers
        - Timeout handling

        Rate limiting ensures compliance with PubTator3 API limits (3 req/s).
        """
        if self.db_session is not None:
            self.db_session.commit()  # no transaction may idle across the request (#249)

        # Rate limit BEFORE making request - CRITICAL for API compliance
        await self.rate_limiter.wait()

        params = {"text": query, "page": page, "sort": self.sort_order, "filters": "{}"}

        # Don't catch exceptions here - let retry_with_backoff handle them!
        # CachedHttpClient handles all caching automatically!
        if self.http_client is None:
            raise RuntimeError("HTTP client not initialized")

        response = await self.http_client.get(
            f"{self.base_url}/search/",
            params=params,
            timeout=30,  # CachedHttpClient respects this
        )

        if response.status_code != 200:
            logger.sync_error(f"Bad status on page {page}: {response.status_code}")
            # For non-retryable status codes, return None
            if response.status_code not in (429, 500, 502, 503, 504):
                return None
            # For retryable status codes, raise HTTPStatusError so retry_with_backoff retries
            response.raise_for_status()

        result: dict[Any, Any] = response.json()
        return result

    # ── Keyword search (paginated) ─────────────────────────────────────

    def _raise_if_paused(self, tracker: "ProgressTracker | None") -> None:
        """No pause inside a flush: the stream checks for one between two pages."""

    def _unfinished(self, run: dict[str, Any] | None) -> dict[str, Any]:
        """The run fields of a checkpoint if that run can go on, else {}."""
        last_page = (run or {}).get("last_page")
        if not run or last_page is None or (self.max_pages and last_page >= self.max_pages):
            return {}
        return {k: v for k, v in run.items() if k in RUN_KEYS}

    def _start_scan(self, checkpoint: dict[str, Any], mode: str) -> int:
        """Set the run state from the checkpoint; returns the first page to read.

        Only the same kind of run may continue an unfinished one: page numbers mean nothing
        under another sort order. An unfinished full run is kept while a smart run goes first.
        """
        run = self._unfinished(checkpoint)
        waiting = self._unfinished(checkpoint.get("interrupted_full"))
        if mode == "full":
            self._interrupted_full = None
            run = run if run.get("mode") == "full" else waiting
        else:
            self._interrupted_full = (run if run.get("mode") == "full" else waiting) or None

        self.sort_order = SORT_BY_MODE.get(mode, SORT_BY_MODE["full"])
        self._consecutive_failures = 0
        self._failed_pages = set()
        self._retry_pages = [dict(entry) for entry in checkpoint.get("retry_pages") or []]
        self._gaps = []
        self._scan_finished = False
        self._run_dirty = False
        self._run_started_at = None
        self._page_count = 0

        # Older full checkpoints have no sort; smart ones without it read by relevance and got
        # stuck in the middle of the corpus.
        resumable = (
            run.get("mode") == mode and run.get("sort", SORT_BY_MODE["full"]) == self.sort_order
        )
        self._aborts = int(run.get("aborts") or 0) if resumable else 0
        if mode == "full":
            # Full run (#291): each gene's evidence is replaced on its first touch in the run and
            # untouched rows are pruned only after a verified complete run. run_started_at and
            # the dirty flag live in the checkpoint so a resume continues the same run.
            resumable = resumable and bool(run.get("run_started_at"))
            if resumable:
                self._run_started_at = datetime.fromisoformat(run["run_started_at"])
                self._run_dirty = bool(run.get("dirty")) or run.get("articles_read") is None
            else:
                self._retry_pages = []  # this run reads every page anyway
                if self.db_session is not None:
                    self._run_started_at = self.db_session.execute(text("SELECT now()")).scalar()
        elif self._aborts:
            resumable = False  # the newest articles matter more than the unreadable pages

        self._resumed_count = int(run.get("count") or 0) if resumable else 0
        self._article_count = self._start_count = self._resumed_count
        self._run_start_count = int(run.get("start_count") or 0) if resumable else 0
        self._articles_read = int(run.get("articles_read") or 0) if resumable else 0
        self._articles_stored = self._articles_read
        start_page = int(run["last_page"]) + 1 if resumable else 1
        logger.sync_info(
            "PubTator run planned",
            mode=mode,
            start_page=start_page,
            checkpoint_page=checkpoint.get("last_page"),
            checkpoint_mode=checkpoint.get("mode"),
            pages_to_retry=sum(len(e["pages"]) for e in self._retry_pages),
        )
        return start_page

    def _has_evidence(self) -> bool:
        if self.db_session is None:
            return False
        return bool(
            self.db_session.execute(
                text("SELECT EXISTS (SELECT 1 FROM gene_evidence WHERE source_name = :s)"),
                {"s": self.source_name},
            ).scalar()
        )

    async def _read_page(self, page: int, query: str, stats: dict[str, Any]) -> dict | None:
        """Fetch a page; None if it failed. Raises once too many pages in a row failed.

        A page without articles is a failure too (the API answers some errors with status 200),
        unless it lies behind the last page: _is_behind_end tells. So is a page that reports a
        much smaller corpus than the pages before: it comes from another or partial index.
        """
        error = "no usable response"
        response: dict | None
        try:
            response = await self._fetch_page(page, query)
        except Exception as e:  # all retries exhausted
            response = None
            error = str(e) or type(e).__name__

        if response:
            total_pages = int(response.get("total_pages") or 0)
            # Articles may be withdrawn during a run, a page's worth at most. After more than that
            # the run aborts, and the next one takes the new size.
            if 0 < total_pages < self._page_count - 1:
                error = f"{total_pages} pages reported, {self._page_count} before"
            elif response.get("results"):
                self._page_count = total_pages or self._page_count
                self._article_count = int(response.get("count") or self._article_count)
                self._consecutive_failures = 0
                return response
            elif page > total_pages > 0:
                self._page_count = total_pages
                self._consecutive_failures = 0
                return response
            else:
                error = "page without results"

        logger.sync_error(f"Failed to fetch page {page} after retries: {error}")
        stats["errors"] += 1
        self._consecutive_failures += 1
        # Each aborted run lets the next one read further ahead: an outage fails every page,
        # a group of unreadable pages ends somewhere
        limit = self.max_consecutive_failures << min(self._aborts, 2)
        if self._consecutive_failures >= limit:
            raise PubTatorUnavailableError(
                f"PubTator unavailable: {self._consecutive_failures} pages in a row failed, "
                f"last page {page}: {error}"
            )
        return None

    @staticmethod
    def _is_short(page: int, response: dict[str, Any]) -> bool:
        """True if a page before the last one lacks articles."""
        total_pages = int(response.get("total_pages") or 0)
        if page >= total_pages:
            return False
        size = int(response.get("page_size") or -(-int(response.get("count") or 0) // total_pages))
        return len(response["results"]) < size

    def _is_behind_end(self, page: int) -> bool:
        return 0 < self._page_count < page

    async def _retry_failed_pages(
        self,
        query: str,
        query_hash: str,
        stats: dict[str, Any],
        tracker: "ProgressTracker | None",
        mode: str,
        flushed_page: int,
    ) -> None:
        """Re-read the pages earlier runs could not read or store.

        At most smart_max_pages are read, the rest waits for the next run. Pages that keep
        failing must not block the main scan: they are given up after MAX_RETRY_ATTEMPTS runs.
        """
        run_sort, run_aborts = self.sort_order, self._aborts
        self._aborts = 0  # no patience for these pages
        budget = self.smart_max_pages or sys.maxsize
        try:
            for entry in self._retry_pages:
                self.sort_order = entry["sort"]
                stored: dict[int, bool] = {}
                for failed_page in list(entry["pages"]):
                    repaired = await self._retry_page(
                        failed_page, entry, query, stats, tracker, stored, budget
                    )
                    if repaired:
                        entry["pages"].remove(failed_page)
                        await self._save_checkpoint(flushed_page, mode, query_hash)
                budget -= len(stored)
                if False in stored.values():
                    entry["attempts"] = entry.get("attempts", 0) + 1
                if entry["pages"] and entry.get("attempts", 0) >= MAX_RETRY_ATTEMPTS:
                    logger.sync_error(
                        "Giving up on PubTator pages until the next full run",
                        pages=entry["pages"],
                    )
                    self._gaps.append(
                        f"gave up on {len(entry['pages'])} page(s) that failed in "
                        f"{MAX_RETRY_ATTEMPTS} runs, a full update reads them again"
                    )
                    entry["pages"] = []
        except PubTatorUnavailableError as e:
            # The main scan finds out itself whether the API is down or only these pages are
            logger.sync_warning("Retry of failed pages stopped", error=str(e))
            entry["attempts"] = entry.get("attempts", 0) + 1
            self._consecutive_failures = 0
        finally:
            self._retry_pages = [e for e in self._retry_pages if e["pages"]]
            self.sort_order, self._aborts = run_sort, run_aborts

    async def _retry_page(
        self,
        failed_page: int,
        entry: dict[str, Any],
        query: str,
        stats: dict[str, Any],
        tracker: "ProgressTracker | None",
        stored: dict[int, bool],
        budget: int,
    ) -> bool:
        """Read one failed page and those its articles may have moved to; True if all stored.

        ``stored`` holds the result per page, so overlapping windows are read once.
        """
        page = last = failed_page
        while page <= last:
            if page not in stored:
                if len(stored) >= budget:
                    return False
                if self._is_paused(tracker):
                    raise SourcePausedError(self.source_name)
                stored[page] = False
                response = await self._read_page(page, query, stats)
                if response:
                    # Behind the end the API may repeat the last page
                    results = [] if self._is_behind_end(page) else response.get("results") or []
                    articles = [a for a in results if a.get("pmid")]
                    genes: dict[str, dict[str, Any]] = {}
                    for article in articles:
                        self._accumulate_gene_data(article, genes, page)
                    failed = await self._flush_buffers(articles, genes, stats, tracker)
                    stored[page] = not failed and not self._is_short(page, response)
            last = failed_page + self._shifted_pages(entry.get("count"))
            if self._page_count:
                last = min(last, self._page_count)
            page += 1
        return all(stored[p] for p in range(failed_page, last + 1))

    def _shifted_pages(self, old_count: int | None) -> int:
        """Pages that articles may have moved back since the corpus had old_count articles."""
        growth = self._article_count - (old_count or self._article_count)
        return max(0, -(-growth // PAGE_SIZE))

    def _unresolvable_symbols(self, symbols: set[str]) -> set[str]:
        """Symbols that are known not to resolve: no gene symbol, or staged for review.

        An approved staging record does resolve, and a symbol whose lookup failed was not staged.
        """
        bad = {s for s in symbols if not is_likely_gene_symbol(clean_gene_text(s))}
        if self.db_session is None or not symbols - bad:
            return bad
        rows = self.db_session.execute(
            text(
                "SELECT original_text FROM gene_normalization_staging WHERE source_name = :s "
                "AND status IN ('pending_review', 'rejected') AND original_text = ANY(:symbols)"
            ),
            {"s": self.source_name, "symbols": sorted(symbols - bad)},
        )
        return bad | {row[0] for row in rows}

    async def _known_share(self, articles: list[dict[str, Any]]) -> float | None:
        """Share of a page's articles that are stored already, among those that can be.

        Only stored evidence records a PMID, so an article without a resolvable gene looks new
        on every run. It counts neither way; a page of nothing else has no share (None).
        """
        known = await self._check_pmids_exist_batch([str(a["pmid"]) for a in articles])
        symbols = [
            {g["symbol"] for g in self._extract_genes_from_highlight(a.get("text_hl"))}
            for a in articles
            if str(a["pmid"]) not in known
        ]
        unresolvable = self._unresolvable_symbols(set().union(*symbols))
        relevant = len(known) + sum(1 for s in symbols if s - unresolvable)
        return len(known) / relevant if relevant else None

    @staticmethod
    def _publication_dates(articles: list[dict[str, Any]]) -> list[date]:
        """Publication dates of a page in page order; dates of an unknown format are left out."""
        dates = []
        for article in articles:
            try:
                dates.append(datetime.fromisoformat(article["date"]).date())
            except (KeyError, TypeError, ValueError):
                pass
        return dates

    async def _stream_process_pubtator(
        self, query: str, tracker: "ProgressTracker | None", mode: str
    ) -> dict[str, Any]:
        """
        Main streaming processor - fetches, processes, and stores data in chunks.

        A smart run reads newest first and ends after a few pages of known articles; a full run
        reads the whole corpus. A run that finished leaves no checkpoint. One that stopped early
        (pause, outage, resources, page limit) leaves the last stored page and continues there.
        Pages that could not be read or stored are listed in the checkpoint for the next run.

        A smart request, which is all the UI and /progress/resume send, also finishes an
        interrupted full run, whose genes hold only the PMIDs read so far. If that run broke off
        at unreadable pages, the new articles are read first and it cannot fail the request.
        """
        if mode != "smart" or self.db_session is None:
            return await self._scan(query, tracker, mode)

        checkpoint = await self._load_checkpoint(query)
        run = self._unfinished(checkpoint)
        full_first = (run.get("mode") == "full" and not run.get("aborts")) or (
            not self._has_evidence()  # the first load must not end at the smart limits
        )
        if full_first:
            logger.sync_info("Smart update starts with the unfinished or missing full run")
            try:
                return await self._scan(query, tracker, "full")
            except PubTatorUnavailableError as e:
                logger.sync_warning("Full run aborted, reading new articles only", error=str(e))
                aborted = e
            stats = await self._scan(query, tracker, "smart")
            return self._with_aborted_full(stats, aborted)

        stats = await self._scan(query, tracker, "smart")
        if not (self._scan_finished and self._interrupted_full):
            return stats
        try:
            full_stats = await self._scan(query, tracker, "full", retry=False)
        except PubTatorUnavailableError as e:
            return self._with_aborted_full(stats, e)
        for key, value in full_stats.items():
            if key in SUMMED_STATS:
                stats[key] += value
        stats["warnings"] = list(dict.fromkeys(stats["warnings"] + full_stats["warnings"]))
        stats["incomplete"] = stats["incomplete"] or full_stats["incomplete"]
        stats["entries_deleted"] = full_stats.get("entries_deleted", 0)
        return stats

    @staticmethod
    def _with_aborted_full(stats: dict[str, Any], error: Exception) -> dict[str, Any]:
        stats["warnings"].append(
            f"incomplete: the full update stopped again and stays unfinished: {error}"
        )
        stats["incomplete"] = True
        return stats

    async def _scan(
        self,
        query: str,
        tracker: "ProgressTracker | None",
        mode: str,
        retry: bool = True,
    ) -> dict[str, Any]:
        """Read the corpus in the order of the mode, from the checkpoint or from page 1."""
        checkpoint = await self._load_checkpoint(query)
        query_hash = self._query_hash(query)
        start_page = self._start_scan(checkpoint, mode)

        # Initialize streaming state
        article_buffer: list[dict[str, Any]] = []
        gene_data_buffer: dict[str, dict[str, Any]] = {}
        stats: dict[str, Any] = {
            "mode": mode,
            "current_page": start_page - 1,
            "total_pages": None,
            **dict.fromkeys(SUMMED_STATS, 0),
            "warnings": [],
        }

        page = start_page
        duplicate_pages = 0
        finished = False  # the run read all it had to
        reached_end = False  # of the corpus
        stopped: Exception | None = None  # raised once the buffered articles are stored
        page_limit = ""  # which limit ended the run
        aborts = 0
        # Last page whose articles are stored; checkpoints never point past it (#291)
        flushed_page = start_page - 1
        # A resumed smart run first meets articles the interrupted run stored: those it buffered
        # when it broke off and those newer articles pushed back. They do not end the run.
        reread_until = 0
        # Known articles end a smart run only behind this publication date
        lookback = datetime.now(timezone.utc).date() - timedelta(days=self.lookback_days)
        newest: date | None = None  # publication date on the last page read

        try:
            if mode == "full" and start_page == 1:
                # From its first stored gene on, this run must be known as unfinished
                await self._save_checkpoint(0, mode, query_hash)
            if self._retry_pages and retry:
                await self._retry_failed_pages(
                    query, query_hash, stats, tracker, mode, flushed_page
                )

            while True:
                if self._is_behind_end(page):
                    logger.sync_info(f"No more results at page {page}")
                    finished = reached_end = True
                    break
                if self._is_paused(tracker):
                    stopped = SourcePausedError(self.source_name)
                    break
                # Check memory usage
                if not self._check_resources():
                    logger.sync_warning("Resource limit reached, saving progress")
                    break
                if self.max_pages and page > self.max_pages:
                    page_limit = f"max_pages ({self.max_pages})"
                    break
                # This limit is per run: an unfinished smart run continues below it next time
                if (
                    mode == "smart"
                    and self.smart_max_pages
                    and page - start_page >= self.smart_max_pages
                ):
                    page_limit = f"smart_update.max_pages ({self.smart_max_pages})"
                    break

                try:
                    response = await self._read_page(page, query, stats)
                except PubTatorUnavailableError as e:
                    stopped = e
                    self._failed_pages.add(page)
                    progressed = int(stats["current_page"]) >= start_page
                    if self._aborts >= MAX_ABORTS:
                        # Leave these pages to the retry list, or no run would ever pass them
                        stats["current_page"] = page
                        aborts = 0 if mode == "smart" else 1
                    else:
                        aborts = 1 if progressed and mode == "full" else self._aborts + 1
                    break
                if self._is_behind_end(page):
                    continue  # ends the run
                if response is None:
                    self._failed_pages.add(page)
                    page += 1
                    continue

                results = response["results"]
                self._articles_read += len(results)
                if self._is_short(page, response):
                    self._failed_pages.add(page)  # stored below, but incomplete

                # Update total pages on first response
                if stats["total_pages"] is None:
                    stats["total_pages"] = self._page_count
                    self._start_count = self._article_count
                    self._run_start_count = self._run_start_count or self._article_count
                    if start_page > 1:
                        reread_until = (
                            start_page
                            + -(-self.chunk_size // PAGE_SIZE)
                            + self._shifted_pages(self._resumed_count)
                        )
                    if tracker:
                        tracker.update(
                            total_pages=stats["total_pages"], total_items=response.get("count", 0)
                        )

                page_articles = [article for article in results if article.get("pmid")]
                known_share = None
                if mode == "smart":
                    dates = self._publication_dates(page_articles)
                    if page == start_page and dates != sorted(dates, reverse=True):
                        self._gaps.append(
                            "PubTator did not return the newest articles first, new articles may "
                            "be missing until a full update"
                        )
                    newest = max(dates, default=None)
                    if page > reread_until and newest and newest < lookback:
                        known_share = await self._known_share(page_articles)

                # Known articles are merged again: an interrupted run may have stored only some
                # of an article's genes
                article_buffer.extend(page_articles)
                for article in page_articles:
                    self._accumulate_gene_data(article, gene_data_buffer, page)
                stats["current_page"] = page

                if known_share is not None:
                    duplicate_pages = (
                        duplicate_pages + 1 if known_share >= self.duplicate_threshold else 0
                    )
                    if duplicate_pages >= self.consecutive_duplicate_pages:
                        logger.sync_info("Smart mode: reached known articles, stopping", page=page)
                        finished = True
                        break

                # Process buffer when it reaches chunk size
                if len(article_buffer) >= self.chunk_size:
                    self._failed_pages |= await self._flush_buffers(
                        article_buffer, gene_data_buffer, stats, tracker
                    )
                    article_buffer.clear()
                    gene_data_buffer.clear()
                    self._articles_stored = self._articles_read
                    await self._save_checkpoint(page, mode, query_hash)
                    flushed_page = page

                # Update progress
                if tracker:
                    tracker.update(
                        current_page=page,
                        current_item=stats["processed_articles"],
                        operation=f"Processing page {page}/{stats['total_pages'] or '?'}",
                    )

                page += 1

        except SourcePausedError as e:
            stopped = e  # while retrying: nothing is buffered yet
        except Exception as e:
            logger.sync_error(f"Error on page {page}: {str(e)}")
            if self.db_session is not None:
                self.db_session.rollback()  # the error may have broken the transaction
            # Resume from the last stored page: buffered articles were never written
            await self._save_checkpoint(flushed_page, mode, query_hash)
            raise

        # Flush remaining buffers
        if article_buffer or gene_data_buffer:
            self._failed_pages |= await self._flush_buffers(
                article_buffer, gene_data_buffer, stats, tracker
            )
        self._articles_stored = self._articles_read

        # Final commit before filtering
        if self.db_session is not None:
            self.db_session.commit()

        self._scan_finished = finished
        if stopped is not None:
            await self._save_checkpoint(int(stats["current_page"]), mode, query_hash, aborts)
            raise stopped

        unread = len(self._failed_pages) + sum(len(e["pages"]) for e in self._retry_pages)
        if unread:
            self._gaps.append(
                f"{unread} page(s) could not be read or stored completely, the next run "
                "retries them"
            )
        if not finished:
            gap = f"stopped at page {stats['current_page']}"
            if page_limit:
                gap += f" by {page_limit}"
            if mode == "smart" and (newest is None or newest >= lookback):
                gap += (
                    f", publication date {newest or 'unknown'}, before the look-back to {lookback} "
                    "was covered"
                )
            if not page_limit.startswith("max_pages"):
                gap += "; the next run continues there"
            self._gaps.append(gap)
        elif start_page > 1 and self._article_count != self._run_start_count:
            self._gaps.append(
                f"continued at page {start_page}: articles indexed since the interruption may be "
                "missing until the next smart update"
            )
        if reached_end and mode == "full":
            # Withdrawn articles move others up, past the page that is read next. A few are normal.
            expected = max(self._article_count, self._run_start_count)
            if self._articles_read < expected - max(PAGE_SIZE, expected // 1000):
                self._gaps.append(f"only {self._articles_read} of {expected} articles were read")
            if self._run_dirty and not self._gaps:
                self._gaps.append("pages failed before the run was resumed")
        touched: set[int] = set()
        if reached_end and self._run_started_at is not None and self.db_session is not None:
            touched = self._touched_genes(self._run_started_at)
            if not self._gaps and (excess := self._excessive_prune(touched)):
                self._gaps.append(excess)
        incomplete = bool(self._gaps)
        if self._gaps:
            stats["warnings"].append("incomplete: " + "; ".join(self._gaps))
        stats["incomplete"] = incomplete
        stats["articles_read"] = self._articles_read

        if not finished:
            # Early stop: resume after the last page read, which is stored now.
            logger.sync_warning(
                "PubTator stream stopped early: checkpoint kept, no prune",
                last_page=stats["current_page"],
                mode=mode,
            )
            await self._save_checkpoint(int(stats["current_page"]), mode, query_hash)
        else:
            if reached_end and self._run_started_at is not None:
                if incomplete:
                    logger.sync_warning(
                        "Full run reached the end with gaps or errors: no prune",
                        source_name=self.source_name,
                    )
                elif self.db_session:
                    stats["entries_deleted"] = self._prune_unreported_evidence(
                        self.db_session, touched, stats
                    )
            # The next run starts at page 1 and first repairs the pages that failed.
            await self._clear_checkpoint(query_hash)

        # A full run's rows hold partial data until it completes cleanly; filtering them earlier,
        # also by a smart run, would delete genes with publications still to come (#291).
        if self._run_started_at is not None:
            data_complete = reached_end and not incomplete
        else:
            # A run that ends at PubTator.max_pages reads no further next time
            to_the_end = finished or page_limit.startswith("max_pages")
            data_complete = to_the_end and not unread and not self._interrupted_full
        # Apply final filtering if enabled
        if self.filtering_enabled and self.filter_after_complete and data_complete:
            logger.sync_info(
                "Applying final filter to complete PubTator dataset",
                min_publications=self.min_publications,
            )

            try:
                if self.db_session is None:
                    raise RuntimeError("Database session not initialized")
                # Apply filter on complete database
                filter_stats = apply_database_filter(
                    db=self.db_session,
                    source_name=self.source_name,
                    count_field="publication_count",
                    min_threshold=self.min_publications,
                    entity_name="publications",
                    enabled=self.filtering_enabled,
                )

                # Commit the deletions
                self.db_session.commit()

                # Add filter stats to overall stats
                stats["genes_filtered"] = filter_stats.filtered_count
                stats["genes_kept"] = filter_stats.total_after
                stats["filter_rate"] = filter_stats.filter_rate

                # Log filter statistics (metadata storage removed - method doesn't exist)
                logger.sync_info(
                    "PubTator filter statistics",
                    filtered_count=filter_stats.filtered_count,
                    filter_rate=f"{filter_stats.filter_rate:.1f}%",
                    min_publications=self.min_publications,
                )

            except Exception as e:
                if self.db_session is not None:
                    self.db_session.rollback()
                logger.sync_error(
                    "Failed to apply final filter", source=self.source_name, error_detail=str(e)
                )
                raise
        else:
            # No filtering applied, set stats to reflect all genes kept
            stats["genes_filtered"] = 0
            stats["genes_kept"] = stats["processed_genes"]
            stats["filter_rate"] = 0

        logger.sync_info(
            "PubTator processing complete",
            processed_articles=stats["processed_articles"],
            total_genes_found=stats["processed_genes"],
            genes_kept=stats.get("genes_kept", stats["processed_genes"]),
            genes_filtered=stats.get("genes_filtered", 0),
            filter_rate=f"{stats.get('filter_rate', 0):.1f}%",
            min_publications=self.min_publications if self.filtering_enabled else "disabled",
            last_page=stats["current_page"],
        )

        return stats

    def _touched_genes(self, since: datetime) -> set[int]:
        """Genes whose evidence was written since then."""
        if self.db_session is None:
            return set()
        rows = self.db_session.query(GeneEvidence.gene_id).filter(
            GeneEvidence.source_name == self.source_name, GeneEvidence.updated_at >= since
        )
        return {int(gene_id) for (gene_id,) in rows}

    def _excessive_prune(self, touched: set[int]) -> str | None:
        """Why this run must not prune, if it would delete more genes than a full run may.

        An API that serves only a part of its index from page 1 on looks like a complete run.
        """
        if self.db_session is None or self._run_started_at is None:
            return None
        rows = self.db_session.query(GeneEvidence.gene_id).filter(
            GeneEvidence.source_name == self.source_name
        )
        stale = rows.count() - len(touched)
        # Without the genes this run added, which would hide how many of the old ones are gone
        total = rows.filter(GeneEvidence.created_at < self._run_started_at).count()
        if stale <= max(MIN_PRUNE_ROWS, self.max_prune_share * total):
            return None
        return (
            f"{stale} of {total} genes were not found again ({stale / total:.0%}), more than "
            f"max_prune_share ({self.max_prune_share:.0%}) lets a run delete, so all were kept. "
            "If PubTator really dropped them, raise PubTator.max_prune_share in "
            "config/datasources.yaml and run a full update again"
        )

    def _accumulate_gene_data(
        self, article: dict[str, Any], gene_buffer: dict[str, dict[str, Any]], page: int
    ) -> None:
        """Accumulate gene data from article into buffer, remembering the page it came from."""
        genes = self._extract_genes_from_highlight(article.get("text_hl"))

        for gene in genes:
            gene_symbol = gene.get("symbol", "")
            if not gene_symbol:
                continue

            if gene_symbol not in gene_buffer:
                gene_buffer[gene_symbol] = {
                    "pages": set(),
                    "pmids": set(),
                    "mentions": [],
                    "identifiers": set(),
                    "publication_count": 0,
                    "total_mentions": 0,
                    "evidence_score": 0,
                }

            # Add data
            pmid = str(article.get("pmid", ""))
            gene_buffer[gene_symbol]["pages"].add(page)
            gene_buffer[gene_symbol]["pmids"].add(pmid)
            gene_buffer[gene_symbol]["identifiers"].add(gene.get("identifier", ""))
            gene_buffer[gene_symbol]["mentions"].append(
                {
                    "pmid": pmid,
                    "title": article.get("title", ""),
                    "journal": article.get("journal", ""),
                    "date": article.get("date", ""),
                    "score": article.get("score") or 0,
                    "text": gene.get("text", ""),
                }
            )
            gene_buffer[gene_symbol]["evidence_score"] += article.get("score") or 0

    async def _flush_buffers(
        self,
        article_buffer: list[dict[str, Any]],
        gene_buffer: dict[str, dict[str, Any]],
        stats: dict[str, Any],
        tracker: "ProgressTracker | None" = None,
    ) -> set[int]:
        """
        Flush buffers to database with MERGE logic to prevent data loss.

        CRITICAL: This method merges with existing evidence, not replace it!
        Otherwise we lose all PMIDs from previous chunks.

        Returns the pages holding a gene that an error (an HGNC outage, a failed write) kept
        from being stored. An unknown symbol is staged for review and is not an error.
        """
        if not gene_buffer:
            stats["processed_articles"] += len(article_buffer)
            return set()

        # Process each gene with the parent class method
        # which handles normalization and gene creation
        processed_genes = {}

        for gene_symbol, new_data in gene_buffer.items():
            # Convert sets to lists for the new data
            processed_data = {k: v for k, v in new_data.items() if k != "pages"}
            processed_data["pmids"] = list(new_data["pmids"])
            processed_data["identifiers"] = list(new_data["identifiers"])
            processed_data["publication_count"] = len(processed_data["pmids"])
            processed_data["total_mentions"] = len(processed_data["mentions"])

            # NO FILTERING HERE - moved to end of processing for chunk boundary safety
            # Filtering will be applied after all chunks are processed

            # Calculate average score
            if processed_data["publication_count"] > 0:
                processed_data["evidence_score"] = (
                    processed_data.get("evidence_score", 0) / processed_data["publication_count"]
                )

            # Keep only top mentions
            processed_data["mentions"] = sorted(
                processed_data["mentions"], key=lambda x: x.get("score", 0), reverse=True
            )[:20]

            processed_genes[gene_symbol] = processed_data

        failed_symbols: set[str] = set()
        # Use parent class method to store genes; _merge_into_existing handles merging
        if tracker is not None and self.db_session is not None:
            await self._store_genes_in_database(
                self.db_session,
                processed_genes,
                stats,
                tracker,  # Pass the tracker
                failed_symbols=failed_symbols,
            )
        elif self.db_session is not None:
            # No tracker, process without progress updates
            await self._store_genes_without_tracker(
                self.db_session,
                processed_genes,
                stats,
                failed_symbols,
            )

        # Update stats
        stats["processed_articles"] += len(article_buffer)
        stats["processed_genes"] = stats.get("processed_genes", 0) + len(gene_buffer)

        logger.sync_info(
            f"Flushed buffers: {len(article_buffer)} articles, "
            f"{len(processed_genes)} genes processed (filtering will be applied after all chunks)"
        )
        failed_pages: set[int] = set().union(*(gene_buffer[s]["pages"] for s in failed_symbols))
        return failed_pages

    async def _store_genes_without_tracker(
        self,
        db: Session,
        gene_data: dict[str, dict[str, Any]],
        stats: dict[str, Any],
        failed_symbols: set[str],
    ) -> None:
        """
        Store genes without progress tracking.

        Used when tracker is None.
        """
        from app.core.gene_normalizer import normalize_genes_batch_async

        gene_symbols = list(gene_data.keys())
        batch_size = 50
        total_batches = (len(gene_symbols) + batch_size - 1) // batch_size

        for batch_num in range(total_batches):
            start_idx = batch_num * batch_size
            end_idx = min(start_idx + batch_size, len(gene_symbols))
            batch_symbols = gene_symbols[start_idx:end_idx]

            normalization_results = await normalize_genes_batch_async(
                db, batch_symbols, self.source_name
            )

            self._lock_evidence_writes(db)
            for symbol in batch_symbols:
                errors_before = stats["errors"]
                try:
                    stats["genes_processed"] += 1
                    data = gene_data[symbol]

                    norm_result = normalization_results.get(symbol, {})
                    if norm_result.get("status") != "normalized":
                        # An HGNC outage must block the prune; staged not-founds do not.
                        if norm_result.get("status") == "error":
                            stats["errors"] += 1
                        continue

                    gene = await self._get_or_create_gene(db, norm_result, symbol, stats)
                    if gene:
                        await self._create_or_update_evidence(db, gene, data, stats)
                except Exception as e:
                    logger.sync_error("Error processing gene", symbol=symbol, error=str(e))
                    stats["errors"] += 1
                    # Rollback broken transaction so subsequent queries work
                    try:
                        db.rollback()
                    except Exception:
                        pass
                finally:
                    if stats["errors"] > errors_before:
                        failed_symbols.add(symbol)

            try:
                db.commit()
            except Exception as e:
                logger.sync_error(
                    "Batch commit failed, rolling back",
                    batch_num=batch_num + 1,
                    error=str(e),
                )
                db.rollback()
                # The whole batch was lost: count it so a full run does not prune (#291).
                stats["errors"] += len(batch_symbols)
                failed_symbols.update(batch_symbols)

    def _merge_into_existing(
        self, existing: GeneEvidence, evidence_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """MERGE evidence instead of replacing it, or later chunks would drop earlier PMIDs.

        The exception is a full run's first touch of a gene, which replaces the old run's data.
        None if the row knows all of it: smart runs read known articles again, and updated_at
        is the source's "last updated".
        """
        started = self._run_started_at
        first_touch = started is not None and existing.updated_at < started
        if existing.evidence_data and not first_touch:
            if all(
                set(evidence_data[key]) <= set(existing.evidence_data.get(key) or [])
                for key in ("pmids", "identifiers")
            ):
                return None
            evidence_data = self._merge_evidence_data(existing.evidence_data, evidence_data)
        existing.updated_at = func.now()  # marks the touch even if the data stays the same
        return evidence_data

    def _merge_evidence_data(self, existing_data: dict, new_data: dict) -> dict:
        """
        Merge new PubTator evidence with existing evidence.

        CRITICAL: This prevents data loss when processing in chunks!
        - Merges PMIDs (union)
        - Combines mentions (deduped by PMID)
        - Recalculates scores and counts
        - Preserves top mentions by score
        """
        merged = existing_data.copy() if existing_data else {}

        # Merge PMIDs (union of sets to avoid duplicates)
        existing_pmids = set(merged.get("pmids", []))
        new_pmids = set(new_data.get("pmids", []))
        merged["pmids"] = list(existing_pmids | new_pmids)

        # Merge identifiers
        existing_ids = set(merged.get("identifiers", []))
        new_ids = set(new_data.get("identifiers", []))
        merged["identifiers"] = list(existing_ids | new_ids)

        # Merge mentions (deduplicate by PMID, keep highest score)
        mentions_by_pmid = {}

        # Add existing mentions
        for mention in merged.get("mentions", []):
            pmid = mention.get("pmid")
            if pmid:
                mentions_by_pmid[pmid] = mention

        # Add/update with new mentions (overwrites if same PMID with better data)
        for mention in new_data.get("mentions", []):
            pmid = mention.get("pmid")
            if pmid:
                # Keep the mention with higher score if duplicate
                if pmid in mentions_by_pmid:
                    if mention.get("score", 0) > mentions_by_pmid[pmid].get("score", 0):
                        mentions_by_pmid[pmid] = mention
                else:
                    mentions_by_pmid[pmid] = mention

        # Sort mentions by score and keep top 20 for display
        all_mentions = sorted(
            mentions_by_pmid.values(), key=lambda x: x.get("score", 0), reverse=True
        )
        merged["mentions"] = all_mentions[:20]  # Keep top 20 for UI
        merged["top_mentions"] = all_mentions[:5]  # Keep top 5 for quick display

        # Update counts
        merged["publication_count"] = len(merged["pmids"])
        # Legacy key kept for compatibility: size of the merged retained sample, not a total
        merged["total_mentions"] = len(mentions_by_pmid)

        # Recalculate average evidence score
        total_score = sum(m.get("score", 0) for m in mentions_by_pmid.values())
        merged["evidence_score"] = total_score / len(mentions_by_pmid) if mentions_by_pmid else 0

        # Add metadata
        merged["last_updated"] = datetime.now(timezone.utc).isoformat()
        merged["search_query"] = new_data.get("search_query", merged.get("search_query", ""))

        logger.sync_debug(
            f"Merged evidence: {len(existing_pmids)} existing + {len(new_pmids)} new = "
            f"{len(merged['pmids'])} total PMIDs"
        )

        return merged

    @staticmethod
    def _query_hash(query: str) -> str:
        # MD5 used for cache key fingerprinting, not security
        return hashlib.md5(query.encode(), usedforsecurity=False).hexdigest()[:8]

    async def _load_checkpoint(self, query: str) -> dict[str, Any]:
        """Load the query's checkpoint from the DataSourceProgress table."""
        logger.sync_debug("Starting checkpoint load for PubTator")

        if self.db_session is None:
            return {}

        progress = (
            self.db_session.query(DataSourceProgress).filter_by(source_name="PubTator").first()
        )

        logger.sync_debug(
            "Database query complete",
            progress_found=progress is not None,
            has_metadata=progress.progress_metadata is not None if progress else False,
        )

        if progress:
            # Log the raw metadata from database
            logger.sync_debug(
                "Progress record found",
                current_page=progress.current_page,
                status=progress.status.value if progress.status else None,
                metadata_type=type(progress.progress_metadata).__name__,
                metadata_content=progress.progress_metadata,
            )

            if progress.progress_metadata:
                checkpoint = progress.progress_metadata
                checkpoint_data: dict[str, Any] = checkpoint
                logger.sync_info(
                    "Checkpoint loaded successfully",
                    last_page=checkpoint_data.get("last_page"),
                    mode=checkpoint_data.get("mode"),
                    query_hash=checkpoint_data.get("query_hash"),
                )
                if checkpoint_data.get("query_hash") not in (None, self._query_hash(query)):
                    logger.sync_warning("Query changed, starting from beginning")
                    return {}
                return checkpoint_data
            else:
                logger.sync_warning("Progress record exists but metadata is empty")
        else:
            logger.sync_info("No checkpoint found for PubTator - starting fresh")

        return {}

    async def _save_checkpoint(
        self, page: int, mode: str, query_hash: str, aborts: int = 0
    ) -> None:
        """Save checkpoint to DataSourceProgress table."""
        if self.db_session is None:
            return

        progress = (
            self.db_session.query(DataSourceProgress).filter_by(source_name="PubTator").first()
        )

        if not progress:
            progress = DataSourceProgress(source_name="PubTator")
            self.db_session.add(progress)

        run_started_at = self._run_started_at
        # Pages after the checkpoint are read again anyway
        failed = [p for p in self._failed_pages if p <= page]
        progress.progress_metadata = {
            **self._other_metadata(progress),
            "last_page": page,
            "mode": mode,
            "sort": SORT_BY_MODE.get(mode, SORT_BY_MODE["full"]),
            "query_hash": query_hash,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "run_started_at": run_started_at.isoformat() if run_started_at else None,
            "articles_read": self._articles_stored,
            "aborts": aborts,
            # A page that failed means this run can never prune
            "dirty": self._run_dirty or bool(failed),
            "count": self._article_count,
            "start_count": self._run_start_count,
            "retry_pages": self._pages_to_retry(failed),
            "interrupted_full": self._interrupted_full,
        }
        progress.current_page = page

        self.db_session.commit()
        logger.sync_debug(f"Checkpoint saved at page {page}")

    async def _clear_checkpoint(self, query_hash: str) -> None:
        """Drop the resume checkpoint of a finished run; only work for later runs stays listed."""
        if self.db_session is None:
            return
        progress = (
            self.db_session.query(DataSourceProgress).filter_by(source_name="PubTator").first()
        )
        if progress:
            metadata = self._other_metadata(progress)
            left = {
                "retry_pages": self._pages_to_retry(self._failed_pages),
                "interrupted_full": self._interrupted_full,
            }
            if any(left.values()):
                metadata |= {"query_hash": query_hash} | {k: v for k, v in left.items() if v}
            progress.progress_metadata = metadata
            self.db_session.commit()

    @staticmethod
    def _other_metadata(progress: DataSourceProgress) -> dict[str, Any]:
        """Metadata that is not ours: startup keeps auto_update and the display names there."""
        metadata: dict[str, Any] = progress.progress_metadata or {}
        return {k: v for k, v in metadata.items() if k not in CHECKPOINT_KEYS}

    def _pages_to_retry(self, failed: Iterable[int]) -> list[dict[str, Any]]:
        """Unrepaired pages of earlier runs plus the given ones of this run."""
        entries = [dict(e) for e in self._retry_pages if e["pages"]]
        if pages := sorted(failed):
            # The count from the start of the scan: articles added since have moved the pages
            entries.append({"sort": self.sort_order, "count": self._start_count, "pages": pages})
        return entries

    async def _check_pmids_exist_batch(self, pmids: list[str]) -> set[str]:
        """
        Check which PMIDs already exist using database query.

        Uses PostgreSQL's efficient JSONB containment to check for existing PMIDs
        without loading all PMIDs into memory. Returns empty set on DB errors
        (safe fallback — just processes some duplicates, no data loss).

        Args:
            pmids: List of PMIDs to check

        Returns:
            Set of PMIDs that already exist in the database
        """
        if not pmids:
            return set()

        if self.db_session is None:
            return set()

        try:
            result = self.db_session.execute(
                text("""
                    SELECT DISTINCT pmid
                    FROM gene_evidence,
                         LATERAL jsonb_array_elements_text(evidence_data->'pmids') AS pmid
                    WHERE source_name = 'PubTator'
                    AND pmid = ANY(:pmid_list)
                """),
                {"pmid_list": pmids},
            ).fetchall()

            return {str(row[0]) for row in result}
        except Exception as e:
            logger.sync_warning(
                "PMID existence check failed — treating all as new",
                error=str(e),
                pmid_count=len(pmids),
            )
            # Rollback the broken transaction so subsequent queries work
            try:
                self.db_session.rollback()
            except Exception:
                pass
            return set()

    def _extract_genes_from_highlight(self, text_hl: str | None) -> list[dict]:
        """Extract gene annotations from PubTator3's highlighted text."""

        if not text_hl:
            return []

        genes = []
        seen = set()

        # Pattern: @GENE_symbol @GENE_id @@@display@@@ (allow hyphens/dots e.g. NKX2-1, HLA-DRB1)
        pattern = r"@GENE_([\w.-]+)\s+@GENE_(\d+)\s+@@@([^@]+)@@@"

        for match in re.finditer(pattern, text_hl):
            symbol = match.group(1)
            gene_id = match.group(2)
            display = match.group(3)

            key = f"{symbol}:{gene_id}"
            if key not in seen:
                seen.add(key)
                genes.append(
                    {
                        "text": display,
                        "identifier": gene_id,
                        "type": "Gene",
                        "symbol": symbol,
                    }
                )

        return genes

    def _check_resources(self) -> bool:
        """Check if system resources are adequate."""
        try:
            import psutil

            memory_percent = psutil.virtual_memory().percent
            if memory_percent > 85:
                logger.sync_warning(f"High memory usage: {memory_percent}%")
                return False
            return True
        except ImportError:
            return True  # Continue if psutil not available

    def is_kidney_related(self, record: dict[str, Any]) -> bool:
        """Always True as we pre-filter with kidney query."""
        return True

    def _get_source_detail(self, evidence_data: dict[str, Any]) -> str:
        """Generate source detail string for evidence."""
        # total_mentions is a retained-sample size, not a cumulative total (#281)
        pub_count = evidence_data.get("publication_count", 0)
        return f"PubTator: {pub_count} publications"
