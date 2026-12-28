"""
Abstract base class for all data source clients.

This module provides a unified architecture for data source implementations,
enforcing consistent patterns for fetching, processing, and storing data.
"""

import asyncio
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.database import get_db_context
from app.core.logging import get_logger
from app.core.progress_tracker import ProgressTracker
from app.crud.gene import gene_crud
from app.db.safe_sql import refresh_score_views
from app.models.gene import Gene, GeneEvidence
from app.models.progress import DataSourceProgress, SourceStatus
from app.schemas.gene import GeneCreate

logger = get_logger(__name__)


def _refresh_scores() -> bool:
    """Refresh in a session of this thread: a cancelled task closes its own at once."""
    with get_db_context() as db:
        return refresh_score_views(db)


class SourcePausedError(Exception):
    """An admin paused this source: stop at the current boundary, keep what is stored."""


class DataSourceClient(ABC):
    """
    Abstract base class for all data source clients.

    Implements the Template Method pattern to ensure consistent data processing
    workflows across all data sources while allowing specific implementations
    to customize the data fetching and processing logic.
    """

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
    ):
        """Initialize the data source client with shared services."""
        # BUGFIX: Removed the faulty 'or' logic. The dependencies are now
        # correctly created and passed in by the UnifiedDataSource or TaskMixin.
        # This constructor should simply assign them.
        self.cache_service = cache_service
        self.http_client = http_client
        self.db_session = db_session

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Return the name of this data source."""
        pass

    @property
    @abstractmethod
    def namespace(self) -> str:
        """Return the cache namespace for this data source."""
        pass

    @abstractmethod
    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> Any:
        """
        Fetch raw data from the external source.

        Args:
            tracker: Progress tracker for real-time updates
            mode: Update mode - "smart" (incremental) or "full" (complete refresh)

        Returns:
            Raw data in whatever format the source provides
        """
        pass

    @abstractmethod
    async def process_data(self, raw_data: Any) -> dict[str, Any]:
        """
        Process raw data into structured gene information.

        Args:
            raw_data: Raw data from fetch_raw_data()

        Returns:
            Dictionary mapping gene symbols to their aggregated data
        """
        pass

    @abstractmethod
    def is_kidney_related(self, record: dict[str, Any]) -> bool:
        """
        Check if a data record is kidney-related.

        Args:
            record: Individual data record from the source

        Returns:
            True if the record is kidney-related
        """
        pass

    async def update_data(
        self, db: Session, tracker: ProgressTracker, mode: str = "smart"
    ) -> dict[str, Any]:
        """
        Template method for the complete data update process.

        This method implements the common workflow:
        1. Initialize statistics
        2. Fetch raw data from source
        3. Process data into gene information
        4. Store processed data in database (upsert in place)
        5. Full mode only: prune evidence for genes the source no longer reports,
           and only after the replacement completed without errors (#291)
        6. Return comprehensive statistics

        Args:
            db: Database session
            tracker: Progress tracker for real-time updates
            mode: Update mode - "smart" (incremental) or "full" (complete refresh)

        Returns:
            Dictionary with comprehensive update statistics
        """
        stats = self._initialize_stats()

        try:
            tracker.start(f"Starting {self.source_name} update (mode: {mode})")
            logger.sync_info("Starting data update", source_name=self.source_name, mode=mode)

            # Step 1: Fetch raw data
            tracker.update(operation="Fetching data from source")
            logger.sync_info("Fetching data from source", source_name=self.source_name)

            # Check if fetch_raw_data accepts mode parameter
            import inspect

            sig = inspect.signature(self.fetch_raw_data)
            if "mode" in sig.parameters:
                raw_data = await self.fetch_raw_data(tracker=tracker, mode=mode)
            else:
                raw_data = await self.fetch_raw_data(tracker=tracker)
            stats["data_fetched"] = True
            self._raise_if_paused(tracker)

            # Step 2: Process data
            tracker.update(operation="Processing and filtering data")
            logger.sync_info("Processing data", source_name=self.source_name)
            processed_data = await self.process_data(raw_data)
            stats["genes_found"] = len(processed_data)

            if not processed_data:
                msg = f"{self.source_name} update returned 0 genes"
                logger.sync_error(
                    "No genes found in data — marking as FAILED",
                    source_name=self.source_name,
                )
                tracker.error(msg)
                stats["error"] = msg
                return stats

            # Step 3: Store in database
            tracker.update(operation="Storing genes in database")
            logger.sync_info(
                "Storing genes in database",
                source_name=self.source_name,
                gene_count=len(processed_data),
            )
            reported_gene_ids: set[int] = set()
            await self._store_genes_in_database(
                db, processed_data, stats, tracker, reported_gene_ids
            )

            incomplete = self._incomplete_reason()
            if incomplete:
                # The gene list may lack valid genes: absence from it proves nothing (#438)
                stats["warnings"].append(incomplete)
                logger.sync_warning(incomplete, source_name=self.source_name, mode=mode)
            elif mode == "full":
                stats["entries_deleted"] = self._prune_unreported_evidence(
                    db, reported_gene_ids, stats
                )

            # Step 4: Finalize
            stats["completed_at"] = datetime.now(timezone.utc).isoformat()
            stats["duration"] = (
                datetime.fromisoformat(stats["completed_at"])
                - datetime.fromisoformat(stats["started_at"])
            ).total_seconds()

            # Get the actual total counts from the database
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

            logger.sync_info(
                "Data update completed",
                source_name=self.source_name,
                total_genes=total_genes,
                total_evidence=total_evidence,
                genes_created=stats["genes_created"],
                evidence_created=stats["evidence_created"],
            )

            await self._publish_scores(db, tracker, stats)
            self._complete(
                tracker,
                stats,
                f"{self.source_name}: {total_genes} genes, {total_evidence} evidence "
                f"(+{stats['genes_created']} new genes, +{stats['evidence_created']} new evidence)",
            )

            return stats

        except SourcePausedError:
            return self._paused_result(tracker, stats)

        except Exception as e:
            logger.sync_error("Data update failed", source_name=self.source_name, error=str(e))
            tracker.error(str(e))
            stats["error"] = str(e)
            stats["completed_at"] = datetime.now(timezone.utc).isoformat()
            raise

    def _incomplete_reason(self) -> str | None:
        """Why this run's gene list may miss valid genes, or None. A reason blocks the prune."""
        return None

    async def _publish_scores(
        self, db: Session, tracker: ProgressTracker | None, stats: dict[str, Any]
    ) -> None:
        """Refresh gene_scores, before the run counts as completed: whoever waits for that reads
        the scores next."""
        db.commit()
        if tracker:
            tracker.update(operation="Refreshing gene scores", force=True)
        if not await asyncio.to_thread(_refresh_scores):
            stats.setdefault("warnings", []).append("gene scores could not be refreshed")

    def _complete(self, tracker: ProgressTracker, stats: dict[str, Any], message: str) -> None:
        """Mark the run completed; warnings stay visible in the operation and error fields."""
        if stats.get("warnings"):
            warning = "; ".join(stats["warnings"])
            message = f"{message}. WARNING: {warning}"
            tracker.progress_record.error_message = warning
        tracker.complete(message)

    def _is_paused(self, tracker: ProgressTracker | None) -> bool:
        """True once an admin paused this source (the API writes the status in its own session)."""
        if tracker is None:
            return False
        idle = not tracker.db.in_transaction()
        status = (
            tracker.db.query(DataSourceProgress.status)
            .filter_by(source_name=self.source_name)
            .scalar()
        )
        if idle:
            tracker.db.commit()  # callers await network next (#249)
        return bool(status == SourceStatus.paused)

    def _raise_if_paused(self, tracker: ProgressTracker | None) -> None:
        if self._is_paused(tracker):
            raise SourcePausedError(self.source_name)

    def _paused_result(
        self, tracker: ProgressTracker | None, stats: dict[str, Any]
    ) -> dict[str, Any]:
        """End a paused run: the status stays paused and the stored rows stay stored."""
        logger.sync_info("Data update paused", source_name=self.source_name)
        if tracker:
            tracker.pause()  # brings the tracker's own stale status in line and broadcasts it
        stats["status"] = "paused"
        stats["completed_at"] = datetime.now(timezone.utc).isoformat()
        return stats

    def _initialize_stats(self) -> dict[str, Any]:
        """Initialize statistics dictionary with common fields."""
        return {
            "source": self.source_name,
            "data_fetched": False,
            "genes_found": 0,
            "genes_processed": 0,
            "genes_created": 0,
            "genes_updated": 0,
            "evidence_created": 0,
            "evidence_updated": 0,
            "errors": 0,
            "warnings": [],
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None,
            "duration": None,
        }

    def _prune_unreported_evidence(
        self, db: Session, reported_gene_ids: set[int], stats: dict[str, Any]
    ) -> int:
        """Delete this source's evidence for genes absent from a completed full refresh.

        Old evidence is kept whenever the replacement had errors or resolved no genes, so a
        partial or failed refresh never removes rows it did not replace.
        """
        if stats["errors"] or not reported_gene_ids:
            logger.sync_warning(
                "Full mode: skipping prune of old evidence after incomplete replacement",
                source_name=self.source_name,
                errors=stats["errors"],
                reported_genes=len(reported_gene_ids),
            )
            return 0

        deleted = (
            db.query(GeneEvidence)
            .filter(
                GeneEvidence.source_name == self.source_name,
                GeneEvidence.gene_id.notin_(reported_gene_ids),
            )
            .delete(synchronize_session=False)
        )
        db.commit()
        logger.sync_info(f"Full mode: pruned {deleted} obsolete {self.source_name} entries")
        return int(deleted)

    async def _store_genes_in_database(
        self,
        db: Session,
        gene_data: dict[str, Any],
        stats: dict[str, Any],
        tracker: ProgressTracker | None,
        reported_gene_ids: set[int] | None = None,
        failed_symbols: set[str] | None = None,
    ) -> None:
        """
        Store processed gene data in the database.

        This method handles the common pattern of:
        1. Getting or creating genes
        2. Creating/updating evidence records
        3. Tracking statistics and progress

        Args:
            db: Database session
            gene_data: Processed gene data from process_data()
            stats: Statistics dictionary to update
            tracker: Progress tracker for updates
            reported_gene_ids: Collects the genes this data resolved to
            failed_symbols: Collects symbols whose evidence was not stored because of an error
                (a definitively unknown symbol is not an error)
        """
        from app.core.gene_normalizer import normalize_genes_batch_async

        # Get list of gene symbols for batch normalization
        gene_symbols = list(gene_data.keys())

        # Evidence written per gene in this run, so a second symbol for it merges (#366)
        written: dict[int, dict[str, Any]] = {}

        # Normalize gene symbols in batches
        batch_size = 50
        total_batches = (len(gene_symbols) + batch_size - 1) // batch_size

        for batch_num in range(total_batches):
            start_idx = batch_num * batch_size
            end_idx = min(start_idx + batch_size, len(gene_symbols))
            batch_symbols = gene_symbols[start_idx:end_idx]

            self._raise_if_paused(tracker)
            if tracker:
                tracker.update(
                    operation=f"Processing gene batch {batch_num + 1}/{total_batches}",
                    current_item=start_idx,
                    total_items=len(gene_symbols),
                )

            # Track batch-level additions for tracker update
            batch_added = 0
            batch_updated = 0
            batch_failed = 0

            # Normalize gene symbols
            normalization_results = await normalize_genes_batch_async(
                db, batch_symbols, self.source_name
            )

            # Before the first gene, so writers of one source never wait for each other's genes
            # while holding their own
            self._lock_evidence_writes(db)

            # Process each gene in the batch
            for symbol in batch_symbols:
                errors_before = stats["errors"]
                try:
                    # Use SAVEPOINT so failures only rollback this gene.
                    # The context manager auto-commits on success and
                    # auto-rolls-back on exception.
                    with db.begin_nested():
                        stats["genes_processed"] += 1
                        data = gene_data[symbol]

                        # Get normalized gene info
                        norm_result = normalization_results.get(symbol, {})
                        if norm_result.get("status") != "normalized":
                            # An HGNC outage must block the prune; staged not-founds do not.
                            if norm_result.get("status") == "error":
                                stats["errors"] += 1
                                batch_failed += 1
                            logger.sync_debug("Skipping unnormalized gene", symbol=symbol)
                            continue

                        # Get or create gene
                        gene = await self._get_or_create_gene(db, norm_result, symbol, stats)

                        if gene:
                            if reported_gene_ids is not None:
                                reported_gene_ids.add(int(gene.id))
                            if gene.id in written:
                                data = self._merge_evidence_data(written[gene.id], data)
                            written[gene.id] = data
                            # Create or update evidence
                            prev_created = stats["evidence_created"]
                            prev_updated = stats["evidence_updated"]
                            await self._create_or_update_evidence(db, gene, data, stats)
                            if stats["evidence_created"] > prev_created:
                                batch_added += 1
                            elif stats["evidence_updated"] > prev_updated:
                                batch_updated += 1

                except Exception as e:
                    logger.sync_error("Error processing gene", symbol=symbol, error=str(e))
                    stats["errors"] += 1
                    batch_failed += 1
                finally:
                    if failed_symbols is not None and stats["errors"] > errors_before:
                        failed_symbols.add(symbol)

            # Commit batch (with rollback recovery)
            try:
                db.commit()
            except Exception as e:
                logger.sync_error(
                    "Batch commit failed, rolling back",
                    batch_num=batch_num + 1,
                    error=str(e),
                )
                db.rollback()
                # The whole batch was lost: count it so the run is not reported clean and a
                # full refresh does not prune old evidence (#291).
                stats["errors"] += len(batch_symbols)
                if failed_symbols is not None:
                    failed_symbols.update(batch_symbols)
                batch_added = batch_updated = 0
                batch_failed = len(batch_symbols)

            # Update tracker with batch results
            if tracker:
                tracker.update(
                    items_added=batch_added,
                    items_updated=batch_updated,
                    items_failed=batch_failed,
                )

    def _merge_evidence_data(
        self, existing_data: dict[str, Any], new_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Merge two records for one gene: union lists, keep the larger number, recount.

        ponytail: numbers (scores) take the max instead of being recomputed from the merged
        lists; a source whose score needs more than that overrides this method.
        """
        merged = {**existing_data, **new_data}
        for key, old in existing_data.items():
            new = new_data.get(key)
            if isinstance(old, list) and isinstance(new, list):
                merged[key] = old + [v for v in new if v not in old]
            elif type(old) in (int, float) and type(new) in (int, float):
                merged[key] = max(old, new)
        for key, value in merged.items():  # panels -> panel_count, validities -> validity_count
            if isinstance(value, list):
                count_key = (key[:-3] + "y" if key.endswith("ies") else key[:-1]) + "_count"
                if count_key in merged:
                    merged[count_key] = len(value)
        return merged

    @staticmethod
    def _gene_by_hgnc_id(db: Session, hgnc_id: str, *symbols: str) -> Gene | None | Literal[False]:
        """The gene holding hgnc_id, or False when its symbol and aliases match none of ours.

        A wrong stored ID (DLX4 held PHIP's HGNC:15673) must not pull another gene's evidence.
        """
        gene = db.query(Gene).filter(Gene.hgnc_id == hgnc_id).first()
        names = {s.upper() for s in symbols if s}
        if gene and names.isdisjoint(
            {str(gene.approved_symbol).upper(), *(a.upper() for a in gene.aliases or [])}
        ):
            logger.sync_warning(
                "HGNC ID held by a different gene, not merging",
                hgnc_id=hgnc_id,
                stored_symbol=gene.approved_symbol,
                symbols=sorted(names),
            )
            return False
        return gene

    async def _get_or_create_gene(
        self, db: Session, norm_result: dict[str, Any], original_symbol: str, stats: dict[str, Any]
    ) -> Gene | None:
        """Get existing gene or create new one from normalization result."""
        approved_symbol = norm_result.get("approved_symbol")
        hgnc_id = norm_result.get("hgnc_id")

        if not approved_symbol:
            return None

        # Try to get existing gene by symbol first
        gene = gene_crud.get_by_symbol(db, approved_symbol)

        # If not found by symbol, try by HGNC ID (in case of symbol changes)
        if not gene and hgnc_id:
            gene = self._gene_by_hgnc_id(db, hgnc_id, approved_symbol, original_symbol)
            if gene is False:
                return None

        if not gene:
            gene_create = GeneCreate(
                approved_symbol=approved_symbol,
                hgnc_id=hgnc_id,
                aliases=[original_symbol] if original_symbol != approved_symbol else [],
            )
            try:
                # Flush-only inside its own savepoint: the caller owns the transaction and
                # commits the gene together with its evidence (#292).
                with db.begin_nested():
                    gene = gene_crud.create(db, gene_create, commit=False)
                stats["genes_created"] += 1
                logger.sync_debug(
                    "Created new gene", approved_symbol=approved_symbol, hgnc_id=hgnc_id
                )
            except IntegrityError:
                # Race: another task created the gene; only our savepoint was rolled back.
                logger.sync_debug(
                    "Gene constraint violation, retrying fetch",
                    approved_symbol=approved_symbol,
                    hgnc_id=hgnc_id,
                )
                gene = gene_crud.get_by_symbol(db, approved_symbol)
                if not gene and hgnc_id:
                    gene = self._gene_by_hgnc_id(db, hgnc_id, approved_symbol, original_symbol)
                    if gene is False:
                        return None

                if gene:
                    stats["genes_updated"] += 1
                    logger.sync_debug(
                        "Found gene after race condition",
                        approved_symbol=gene.approved_symbol,
                        hgnc_id=gene.hgnc_id,
                    )
                else:
                    logger.sync_error(
                        "Race condition: gene still not found after creation attempt",
                        approved_symbol=approved_symbol,
                        hgnc_id=hgnc_id,
                    )
                    return None
            except Exception as e:
                # Only this gene's savepoint was rolled back; earlier work stays pending.
                stats["errors"] = stats.get("errors", 0) + 1
                logger.sync_error(
                    "Error creating gene",
                    approved_symbol=approved_symbol,
                    original_symbol=original_symbol,
                    hgnc_id=hgnc_id,
                    error=str(e),
                    error_type=type(e).__name__,
                )
                return None
        else:
            stats["genes_updated"] += 1

        return gene

    def _lock_evidence_writes(self, db: Session) -> None:
        """Serialise evidence writers of this source until the current transaction ends.

        Two overlapping runs would otherwise both see "no row yet" and insert one each. The
        timeout turns a wait that can never end (two sessions on one event loop) into an error.
        """
        db.execute(
            text(
                "SELECT set_config('lock_timeout', '10s', true), "
                "pg_advisory_xact_lock(hashtext(:key))"
            ),
            {"key": f"gene_evidence:{self.source_name}"},
        )

    def _find_evidence(self, db: Session, gene: Gene) -> GeneEvidence | None:
        """This source's committed or pending row for the gene, never a stale cached copy."""
        db.flush()  # populate_existing would drop unflushed changes
        row: GeneEvidence | None = (
            db.query(GeneEvidence)
            .filter(
                GeneEvidence.gene_id == gene.id,
                GeneEvidence.source_name == self.source_name,
            )
            .order_by(GeneEvidence.id)
            .populate_existing()
            .first()
        )
        return row

    def _merge_into_existing(
        self, existing: GeneEvidence, evidence_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """New evidence_data for an existing row, None to leave it; the default replaces it."""
        return evidence_data

    async def _create_or_update_evidence(
        self, db: Session, gene: Gene, evidence_data: dict[str, Any], stats: dict[str, Any]
    ) -> None:
        """Create or update evidence record for a gene.

        Ensures ONE evidence record per source per gene: writers of a source are serialised by
        an advisory lock, and an insert that still collides with a writer that did not take the
        lock becomes an update.
        """
        try:
            self._lock_evidence_writes(db)
            existing = self._find_evidence(db, gene)
            clean_evidence = self._clean_data_for_json(evidence_data)

            if existing is None:
                evidence = GeneEvidence(
                    gene_id=gene.id,
                    source_name=self.source_name,
                    source_detail=self._get_source_detail(evidence_data),
                    evidence_data=clean_evidence,
                    evidence_date=datetime.now(timezone.utc).date(),
                )
                try:
                    # Own savepoint: a collision rolls back only this insert, not the batch.
                    with db.begin_nested():
                        db.add(evidence)
                        db.flush()
                    stats["evidence_created"] += 1
                    logger.sync_debug(
                        "Created evidence for gene",
                        gene_symbol=gene.approved_symbol,
                        source_name=self.source_name,
                    )
                    return
                except IntegrityError:
                    existing = self._find_evidence(db, gene)
                    if existing is None:
                        raise  # not a duplicate row: a real constraint violation

            merged = self._merge_into_existing(existing, clean_evidence)
            if merged is None:
                return
            with db.begin_nested():  # a rejected update must not break the caller's transaction
                existing.source_detail = self._get_source_detail(merged)
                existing.evidence_data = merged
                existing.evidence_date = datetime.now(timezone.utc).date()
                db.flush()
            stats["evidence_updated"] += 1
            logger.sync_debug(
                "Updated evidence for gene",
                gene_symbol=gene.approved_symbol,
                source_name=self.source_name,
            )

        except Exception as e:
            logger.sync_error(
                "Error creating/updating evidence for gene",
                gene_symbol=gene.approved_symbol,
                error=str(e),
            )
            stats["errors"] += 1

    def _clean_data_for_json(self, data: Any) -> Any:
        """Clean data by replacing NaN/None values for JSON serialization."""
        if isinstance(data, dict):
            return {k: self._clean_data_for_json(v) for k, v in data.items()}
        elif isinstance(data, list):
            return [self._clean_data_for_json(item) for item in data]
        elif isinstance(data, set):
            return list(data)  # Convert sets to lists
        elif str(data).lower() in ("nan", "none", "null") or data is None:
            return ""
        else:
            return data

    def _get_source_detail(self, evidence_data: dict[str, Any]) -> str:
        """
        Generate a source detail string from evidence data.

        Subclasses can override this to provide source-specific details.
        """
        return f"Data from {self.source_name}"
