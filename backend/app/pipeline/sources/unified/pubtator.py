"""
Unified PubTator data source implementation with streaming architecture.

This module implements stream-processing for unlimited results with constant memory usage,
proper evidence merging to prevent data loss, and checkpoint-based resume capability.
"""

import asyncio
import hashlib
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.datasource_config import get_source_parameter
from app.core.logging import get_logger
from app.core.retry_utils import RetryConfig, SimpleRateLimiter, retry_with_backoff
from app.models.gene import Gene, GeneEvidence
from app.models.progress import DataSourceProgress
from app.pipeline.sources.unified.base import UnifiedDataSource
from app.pipeline.sources.unified.filtering_utils import (
    apply_database_filter,
    validate_threshold_config,
)

if TYPE_CHECKING:
    from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)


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

        self.sort_order = "score desc"
        # Full-run state (#291), set per run in _stream_process_pubtator
        self._run_started_at: datetime | None = None
        self._run_dirty = False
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

            if tracker:
                # Push final stats to tracker before completing
                tracker.update(
                    items_added=stats.get("evidence_created", 0),
                    items_updated=stats.get("evidence_updated", 0),
                    items_failed=stats.get("errors", 0),
                    force=True,
                )
                tracker.complete(
                    f"{self.source_name}: {total_genes} genes, {total_evidence} evidence "
                    f"(+{stats.get('genes_created', 0)} new genes, +{stats.get('evidence_created', 0)} new evidence)"
                )

            return stats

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
        - HTTP caching (Hishel)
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

    async def _stream_process_pubtator(
        self, query: str, tracker: "ProgressTracker | None", mode: str
    ) -> dict[str, Any]:
        """
        Main streaming processor - fetches, processes, and stores data in chunks.

        Key improvements:
        1. No memory accumulation
        2. Checkpoint-based resume
        3. Bulk database operations
        4. Proper error handling
        """
        # Load checkpoint for resume
        checkpoint = await self._load_checkpoint()

        # Detailed logging for checkpoint state
        logger.sync_info(
            "Checkpoint state before processing",
            checkpoint_exists=bool(checkpoint),
            last_page=checkpoint.get("last_page"),
            mode=checkpoint.get("mode"),
            requested_mode=mode,
        )

        start_page = checkpoint.get("last_page", 0) + 1 if checkpoint else 1

        # Debug tracker status
        if tracker:
            logger.sync_info(
                "Tracker status check",
                current_status=str(tracker.progress_record.status),
                status_value=str(tracker.progress_record.status.value)
                if hasattr(tracker.progress_record.status, "value")
                else "No value",
                status_type=type(tracker.progress_record.status).__name__,
                has_checkpoint=bool(checkpoint),
            )

            # Ensure tracker is in running state when resuming
            from app.models.progress import SourceStatus

            if checkpoint and tracker.progress_record.status != SourceStatus.running:
                logger.sync_info(
                    "Resuming from checkpoint - setting status to running",
                    old_status=str(tracker.progress_record.status),
                )
                tracker.resume()  # This sets status to running
                # Force immediate update to ensure status is persisted
                tracker.update(operation=f"Resumed from page {start_page - 1}", force=True)
                # Log status after resume
                logger.sync_info(
                    "Status after resume", new_status=str(tracker.progress_record.status)
                )
        # MD5 used for cache key fingerprinting, not security
        query_hash = hashlib.md5(query.encode(), usedforsecurity=False).hexdigest()[:8]

        # Verify same query on resume
        if checkpoint.get("query_hash") and checkpoint.get("query_hash") != query_hash:
            logger.sync_warning("Query changed, starting from beginning")
            start_page = 1

        # Handle mode change - only reset if switching TO full mode
        if checkpoint and checkpoint.get("mode") and checkpoint.get("mode") != mode:
            logger.sync_info(
                "Mode change detected",
                old_mode=checkpoint.get("mode"),
                new_mode=mode,
                action="resetting" if mode == "full" else "continuing",
            )
            if mode == "full":
                logger.sync_info("Full mode requested - restarting from page 1")
                start_page = 1
            else:
                # Smart mode: continue from checkpoint
                logger.sync_info(
                    "Smart mode requested - continuing from checkpoint", resume_page=start_page
                )
        elif not checkpoint:
            logger.sync_info("No checkpoint found - starting from page 1")
            start_page = 1

        # Full run (#291): each gene's evidence is replaced on its first touch in the run and
        # untouched rows are pruned only after a verified complete run. run_started_at and the
        # dirty flag live in the checkpoint so a resume continues the same run.
        self._run_started_at = None
        self._run_dirty = False
        if mode == "full" and self.db_session is not None:
            if start_page > 1 and checkpoint.get("run_started_at"):
                self._run_started_at = datetime.fromisoformat(checkpoint["run_started_at"])
                self._run_dirty = bool(checkpoint.get("dirty"))
            else:
                start_page = 1  # fresh run (also replaces legacy checkpoints without a start)
                self._run_started_at = self.db_session.execute(text("SELECT now()")).scalar()

        # Initialize streaming state
        article_buffer: list[dict[str, Any]] = []
        gene_data_buffer: dict[str, dict[str, Any]] = {}
        stats: dict[str, Any] = {
            "processed_articles": 0,
            "processed_genes": 0,
            "current_page": start_page - 1,
            "total_pages": None,
            "genes_processed": 0,
            "genes_created": 0,
            "genes_updated": 0,
            "evidence_created": 0,
            "evidence_updated": 0,
            "errors": 0,
        }

        # Smart mode: will check PMIDs in batches instead of loading all into memory
        # This reduces memory usage from O(50000) to O(batch_size)

        # Streaming loop
        page = start_page
        consecutive_duplicates = 0
        reached_end = False
        # Last page whose articles are stored; checkpoints never point past it (#291)
        flushed_page = start_page - 1

        while True:
            try:
                # Check memory usage
                if not self._check_resources():
                    logger.sync_warning("Resource limit reached, saving progress")
                    break

                # Fetch page (with automatic caching via CachedHttpClient)
                logger.sync_debug(f"Fetching page {page}")

                try:
                    response = await self._fetch_page(page, query)
                except Exception as e:
                    # All retries exhausted, log and continue with next page
                    logger.sync_error(f"Failed to fetch page {page} after retries: {str(e)}")
                    self._run_dirty = True  # a skipped page means this run can never prune
                    stats["errors"] += 1
                    # Persist the dirty flag without skipping buffered, unstored pages
                    await self._save_checkpoint(flushed_page, mode, query_hash)
                    page += 1
                    continue

                if not response:
                    logger.sync_warning(f"No response for page {page}")
                    break

                results = response.get("results", [])
                if not results:
                    logger.sync_info(f"No more results at page {page}")
                    reached_end = True
                    break

                # Update total pages on first response
                if stats["total_pages"] is None:
                    stats["total_pages"] = response.get("total_pages", 0)
                    if tracker:
                        tracker.update(
                            total_pages=stats["total_pages"], total_items=response.get("count", 0)
                        )

                # Process articles in this page
                # In smart mode, collect articles first then check in batch
                page_articles = []
                for article in results:
                    pmid = str(article.get("pmid", ""))
                    if pmid:
                        page_articles.append(article)

                # Batch check for existing PMIDs in smart mode
                if mode == "smart" and page_articles:
                    # Extract PMIDs from this page
                    page_pmids = [str(a.get("pmid", "")) for a in page_articles]

                    # Check which PMIDs already exist (database query, not memory)
                    existing_pmids_in_page = await self._check_pmids_exist_batch(page_pmids)

                    # Filter out existing articles
                    new_articles_list = [
                        a
                        for a in page_articles
                        if str(a.get("pmid", "")) not in existing_pmids_in_page
                    ]

                    # Track duplicates for early stopping
                    duplicate_count = len(page_articles) - len(new_articles_list)
                    if duplicate_count > len(page_articles) * 0.9:  # >90% duplicates
                        consecutive_duplicates += 1
                    else:
                        consecutive_duplicates = 0

                    # Add new articles to buffer
                    article_buffer.extend(new_articles_list)
                else:
                    # Full mode: add all articles
                    article_buffer.extend(page_articles)

                # Extract and accumulate gene data for new articles only
                # (articles just added to the buffer in this iteration)
                if mode == "smart" and page_articles:
                    # In smart mode, only process genuinely new articles
                    for article in new_articles_list:
                        self._accumulate_gene_data(article, gene_data_buffer)
                elif mode != "smart":
                    # In full mode, process all articles from this page
                    for article in page_articles:
                        self._accumulate_gene_data(article, gene_data_buffer)

                # Check for high duplicate rate in smart mode
                if mode == "smart" and consecutive_duplicates > 100:
                    logger.sync_info("Smart mode: High duplicate rate, stopping")
                    break

                # Process buffer when it reaches chunk size
                if len(article_buffer) >= self.chunk_size:
                    await self._flush_buffers(article_buffer, gene_data_buffer, stats, tracker)
                    article_buffer.clear()
                    gene_data_buffer.clear()

                    # Save checkpoint
                    await self._save_checkpoint(page, mode, query_hash)
                    flushed_page = page

                    # Commit transaction periodically
                    if stats["processed_articles"] % self.transaction_size == 0:
                        if self.db_session is not None:
                            self.db_session.commit()
                        logger.sync_info(
                            f"Transaction committed at {stats['processed_articles']} articles"
                        )

                # Update progress
                stats["current_page"] = page
                if tracker:
                    tracker.update(
                        current_page=page,
                        current_item=stats["processed_articles"],
                        operation=f"Processing page {page}/{stats['total_pages'] or '?'}",
                    )

                # Check stopping conditions
                if self.max_pages and page >= self.max_pages:
                    logger.sync_info(f"Reached max pages limit: {self.max_pages}")
                    break

                page += 1

            except Exception as e:
                logger.sync_error(f"Error on page {page}: {str(e)}")
                # Resume from the last stored page: buffered articles were never written
                await self._save_checkpoint(flushed_page, mode, query_hash)
                raise

        # Flush remaining buffers
        if article_buffer or gene_data_buffer:
            await self._flush_buffers(article_buffer, gene_data_buffer, stats, tracker)
            current_page = int(stats["current_page"]) if stats["current_page"] is not None else 0
            await self._save_checkpoint(current_page, mode, query_hash)

        # Final commit before filtering
        if self.db_session is not None:
            self.db_session.commit()

        if not reached_end:
            # Early stop (resources, max_pages, bad response, smart duplicates): resume later.
            logger.sync_warning(
                "PubTator stream stopped before the last page: checkpoint kept, no prune",
                last_page=stats["current_page"],
                mode=mode,
            )
        else:
            if self._run_started_at is not None and not self._run_dirty and self.db_session:
                touched = {
                    int(gene_id)
                    for (gene_id,) in self.db_session.query(GeneEvidence.gene_id).filter(
                        GeneEvidence.source_name == self.source_name,
                        GeneEvidence.updated_at >= self._run_started_at,
                    )
                }
                stats["entries_deleted"] = self._prune_unreported_evidence(
                    self.db_session, touched, stats
                )
            elif self._run_started_at is not None:
                logger.sync_warning(
                    "Full run reached the end with failed pages or errors: no prune",
                    source_name=self.source_name,
                )
            # Resuming past the last page recovers nothing, so the next run starts at page 1.
            await self._clear_checkpoint()

        # A full run's rows hold partial data until it completes cleanly; filtering them
        # earlier would delete genes whose remaining publications are still to come (#291).
        run_complete = reached_end and not self._run_dirty
        # Apply final filtering if enabled
        if (
            self.filtering_enabled
            and self.filter_after_complete
            and (self._run_started_at is None or run_complete)
        ):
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

    def _accumulate_gene_data(
        self, article: dict[str, Any], gene_buffer: dict[str, dict[str, Any]]
    ) -> None:
        """Accumulate gene data from article into buffer."""
        genes = self._extract_genes_from_highlight(article.get("text_hl"))

        for gene in genes:
            gene_symbol = gene.get("symbol", "")
            if not gene_symbol:
                continue

            if gene_symbol not in gene_buffer:
                gene_buffer[gene_symbol] = {
                    "pmids": set(),
                    "mentions": [],
                    "identifiers": set(),
                    "publication_count": 0,
                    "total_mentions": 0,
                    "evidence_score": 0,
                }

            # Add data
            pmid = str(article.get("pmid", ""))
            gene_buffer[gene_symbol]["pmids"].add(pmid)
            gene_buffer[gene_symbol]["identifiers"].add(gene.get("identifier", ""))
            gene_buffer[gene_symbol]["mentions"].append(
                {
                    "pmid": pmid,
                    "title": article.get("title", ""),
                    "journal": article.get("journal", ""),
                    "date": article.get("date", ""),
                    "score": article.get("score", 0),
                    "text": gene.get("text", ""),
                }
            )
            gene_buffer[gene_symbol]["evidence_score"] += article.get("score", 0)

    async def _flush_buffers(
        self,
        article_buffer: list[dict[str, Any]],
        gene_buffer: dict[str, dict[str, Any]],
        stats: dict[str, Any],
        tracker: "ProgressTracker | None" = None,
    ) -> None:
        """
        Flush buffers to database with MERGE logic to prevent data loss.

        CRITICAL: This method merges with existing evidence, not replace it!
        Otherwise we lose all PMIDs from previous chunks.
        """
        if not gene_buffer:
            return

        # Process each gene with the parent class method
        # which handles normalization and gene creation
        processed_genes = {}

        for gene_symbol, new_data in gene_buffer.items():
            # Convert sets to lists for the new data
            processed_data = new_data.copy()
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

        # Use parent class method to store genes
        # We'll override _create_or_update_evidence to handle merging
        if tracker is not None and self.db_session is not None:
            await self._store_genes_in_database(
                self.db_session,
                processed_genes,
                stats,
                tracker,  # Pass the tracker
            )
        elif self.db_session is not None:
            # No tracker, process without progress updates
            await self._store_genes_without_tracker(
                self.db_session,
                processed_genes,
                stats,
            )

        if stats["errors"]:
            self._run_dirty = True

        # Update stats
        stats["processed_articles"] += len(article_buffer)
        stats["processed_genes"] = stats.get("processed_genes", 0) + len(gene_buffer)

        logger.sync_info(
            f"Flushed buffers: {len(article_buffer)} articles, "
            f"{len(processed_genes)} genes processed (filtering will be applied after all chunks)"
        )

    async def _store_genes_without_tracker(
        self,
        db: Session,
        gene_data: dict[str, dict[str, Any]],
        stats: dict[str, Any],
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

            for symbol in batch_symbols:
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

    async def _create_or_update_evidence(
        self, db: Session, gene: Gene, evidence_data: dict[str, Any], stats: dict[str, Any]
    ) -> None:
        """
        Override parent method to MERGE evidence instead of replacing.

        CRITICAL: This prevents data loss when processing in chunks!
        """
        try:
            # Check if evidence already exists
            existing = (
                db.query(GeneEvidence)
                .filter(
                    GeneEvidence.gene_id == gene.id,
                    GeneEvidence.source_name == self.source_name,
                )
                .first()
            )

            if existing:
                started = self._run_started_at
                # updated_at is still an unflushed func.now() if this run touched the row already
                first_touch = (
                    started is not None
                    and isinstance(existing.updated_at, datetime)
                    and existing.updated_at < started
                )
                # MERGE with existing data, except on a full run's first touch, which replaces
                if existing.evidence_data and not first_touch:
                    merged_data = self._merge_evidence_data(existing.evidence_data, evidence_data)
                else:
                    merged_data = evidence_data

                # Update existing evidence with merged data
                existing.source_detail = self._get_source_detail(merged_data)
                existing.evidence_data = merged_data
                existing.evidence_date = datetime.now(timezone.utc).date()
                existing.updated_at = func.now()  # marks the touch even if data is unchanged
                db.add(existing)
                stats["evidence_updated"] += 1

                logger.sync_debug(
                    "Updated evidence for gene",
                    gene_symbol=gene.approved_symbol,
                    source_name=self.source_name,
                )
            else:
                # Call parent's implementation for new evidence
                await super()._create_or_update_evidence(db, gene, evidence_data, stats)

        except Exception as e:
            logger.sync_error(
                "Error creating/updating evidence for gene",
                gene_symbol=gene.approved_symbol,
                error_detail=str(e),
            )
            stats["errors"] += 1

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

    async def _load_checkpoint(self) -> dict[str, Any]:
        """Load checkpoint from DataSourceProgress table."""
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
                return checkpoint_data
            else:
                logger.sync_warning("Progress record exists but metadata is empty")
        else:
            logger.sync_info("No checkpoint found for PubTator - starting fresh")

        return {}

    async def _save_checkpoint(self, page: int, mode: str, query_hash: str) -> None:
        """Save checkpoint to DataSourceProgress table."""
        if self.db_session is None:
            return

        progress = (
            self.db_session.query(DataSourceProgress).filter_by(source_name="PubTator").first()
        )

        if not progress:
            progress = DataSourceProgress(source_name="PubTator")
            self.db_session.add(progress)

        # Keep it simple - just essentials
        run_started_at = self._run_started_at
        progress.progress_metadata = {
            "last_page": page,
            "mode": mode,
            "query_hash": query_hash,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "run_started_at": run_started_at.isoformat() if run_started_at else None,
            "dirty": self._run_dirty,
        }
        progress.current_page = page

        self.db_session.commit()
        logger.sync_debug(f"Checkpoint saved at page {page}")

    async def _clear_checkpoint(self) -> None:
        """Drop the resume checkpoint once the stream has reached its last page."""
        if self.db_session is None:
            return
        progress = (
            self.db_session.query(DataSourceProgress).filter_by(source_name="PubTator").first()
        )
        if progress:
            progress.progress_metadata = {}
            self.db_session.commit()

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
