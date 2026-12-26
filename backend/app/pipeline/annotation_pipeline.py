"""
Annotation pipeline orchestrator for managing gene annotation updates.
"""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, get_thread_pool_executor
from app.core.logging import get_logger
from app.core.progress_tracker import ProgressTracker
from app.core.resource_monitor import log_resource_checkpoint
from app.core.retry_utils import RetryConfig, retry_with_backoff
from app.core.threads import run_to_end
from app.db.safe_sql import SCORE_VIEWS, refresh_score_views
from app.models.gene import Gene
from app.models.gene_annotation import AnnotationSource, GeneAnnotation
from app.models.progress import DataSourceProgress, SourceStatus
from app.pipeline.sources.annotations.base import BaseAnnotationSource
from app.pipeline.sources.annotations.clinvar import ClinVarAnnotationSource
from app.pipeline.sources.annotations.descartes import DescartesAnnotationSource
from app.pipeline.sources.annotations.ensembl import EnsemblAnnotationSource
from app.pipeline.sources.annotations.gnomad import GnomADAnnotationSource
from app.pipeline.sources.annotations.gtex import GTExAnnotationSource
from app.pipeline.sources.annotations.hgnc import HGNCAnnotationSource
from app.pipeline.sources.annotations.hpo import HPOAnnotationSource
from app.pipeline.sources.annotations.mondo import MondoAnnotationSource
from app.pipeline.sources.annotations.mpo_mgi import MPOMGIAnnotationSource
from app.pipeline.sources.annotations.string_ppi import StringPPIAnnotationSource
from app.pipeline.sources.annotations.uniprot import UniProtAnnotationSource

logger = get_logger(__name__)


def _close_pipeline_session(db: Session) -> None:
    """Close a pipeline session without pooling its session-level timeout override (#249)."""
    try:
        db.rollback()  # a failed or cancelled run's leftover writes must not be committed below
        # SET LOCAL would end with the commit that follows it, so the pipeline uses a plain SET
        # and must undo it before the connection returns to the pool.
        db.execute(text("RESET idle_in_transaction_session_timeout"))
        db.commit()
        db.close()
    except Exception:
        db.invalidate()  # never pool a connection that may still carry the override


# A live run stamps last_update_at every _HEARTBEAT_SECONDS from its own task, in every
# phase; a row silent for _STALE_LOCK_MINUTES belongs to a crashed run (#359)
_HEARTBEAT_SECONDS = 60
_STALE_LOCK_MINUTES = 5

# A source fails (and stays due) when more than this share of the genes it should have answered
# for errored or lost the data they had. Healthy bulk runs lose a handful of renamed genes in
# ~5k, far below 1%; an outage loses most. 10% separates the two with room on both sides, so a
# few odd genes cannot keep a source due forever. Genes without data never count (#360).
_MAX_FAILED_GENE_RATIO = 0.1


def _heartbeat_age_minutes(progress: DataSourceProgress) -> float:
    """Minutes since the run's last heartbeat (last_update_at)."""
    beat = progress.last_update_at or progress.started_at or progress.updated_at
    if beat is None:
        return float("inf")
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - beat).total_seconds() / 60


def pipeline_run_active(db: Session) -> bool:
    """True while an annotation run is alive, including a paused one still finishing sources."""
    progress = db.query(DataSourceProgress).filter_by(source_name="annotation_pipeline").first()
    return bool(
        progress
        and progress.status in (SourceStatus.running, SourceStatus.paused)
        and progress.completed_at is None
        and _heartbeat_age_minutes(progress) < _STALE_LOCK_MINUTES
    )


class UpdateStrategy(str, Enum):
    """Update strategy options."""

    FULL = "full"  # Update all genes
    INCREMENTAL = "incremental"  # Update only changed/new genes
    FORCED = "forced"  # Force refresh regardless of TTL
    SELECTIVE = "selective"  # Update specific sources only


class AnnotationPipeline:
    """
    Main orchestrator for gene annotation updates.

    Coordinates multiple annotation sources, handles errors,
    tracks progress, and manages update strategies.
    """

    def __init__(self, db_session: Session) -> None:
        """
        Initialize the annotation pipeline.

        Args:
            db_session: Database session for operations
        """
        self.db = db_session
        self.progress_tracker: ProgressTracker | None = None
        self.source_name = "annotation_pipeline"  # For progress tracking
        self.checkpoint_data: dict[str, Any] | None = None  # For storing checkpoint state
        # One progress line for all sources running in parallel: source -> current phase
        self._phases: dict[str, str] = {}
        self._sources_done = 0
        self._sources_total = 0
        # Time-remaining estimate: each source's last successful duration (#370)
        self._todo: list[str] = []
        self._finished: set[str] = set()
        self._started: dict[str, float] = {}  # monotonic start per running source
        self._expected: dict[str, float | None] = {}
        # Only a run over every gene may advance a source's next_update; set by run_update
        self._covers_all_genes = True

        # Register available annotation sources
        # These are class types that will be instantiated when needed
        self.sources: dict[str, type[BaseAnnotationSource]] = {
            "hgnc": HGNCAnnotationSource,
            "gnomad": GnomADAnnotationSource,
            "gtex": GTExAnnotationSource,
            "descartes": DescartesAnnotationSource,
            "mpo_mgi": MPOMGIAnnotationSource,
            "string_ppi": StringPPIAnnotationSource,
            "hpo": HPOAnnotationSource,
            "clinvar": ClinVarAnnotationSource,
            "ensembl": EnsemblAnnotationSource,
            "uniprot": UniProtAnnotationSource,
            "mondo": MondoAnnotationSource,  # reads stored HPO annotations + GenCC/ClinGen evidence
        }

    async def run_update(
        self,
        strategy: UpdateStrategy = UpdateStrategy.INCREMENTAL,
        sources: list[str] | None = None,
        gene_ids: list[int] | None = None,
        force: bool = False,
        task_id: str | None = None,
        resume: bool = False,
    ) -> dict[str, Any]:
        """
        Run annotation update with specified strategy.

        Args:
            strategy: Update strategy to use
            sources: Specific sources to update (None = all)
            gene_ids: Specific gene IDs to update (None = all)
            force: Force update regardless of TTL
            task_id: Optional task ID for progress tracking
            resume: Continue a paused/interrupted run from its checkpoint; a fresh
                request never adopts an old checkpoint's sources or genes (#362)

        Returns:
            Dictionary with update results
        """
        start_time = datetime.utcnow()

        # Log connection pool status at pipeline start
        try:
            from app.core.database import get_pool_status

            pool_status = get_pool_status()
            logger.sync_info(
                "Connection pool status at pipeline start",
                checked_out=pool_status.get("checked_out"),
                overflow=pool_status.get("overflow"),
                total=pool_status.get("total"),
            )
        except Exception:
            pass

        logger.sync_info(
            "AnnotationPipeline.run_update started",
            strategy=strategy.value,
            sources=sources,
            gene_ids=gene_ids[:5] if gene_ids else None,
            force=force,
            task_id=task_id,
        )

        # Read before the lock recovery: a crashed run's row stops being resumable there
        checkpoint = await self._load_checkpoint() if resume else None

        # Recover from a crashed run's lock, but never start next to a live run (#359)
        if self._recover_stale_lock(keep_checkpoint=checkpoint is not None):
            return {
                "status": "already_running",
                "success": False,
                "sources_updated": 0,
                "errors": [],
                "message": "An annotation update is already running",
            }

        # Initialize progress tracking
        self.progress_tracker = ProgressTracker(self.db, self.source_name)
        if not checkpoint:
            # Until this run saves its own checkpoint, a restart must not find an older run's
            self.progress_tracker.progress_record.progress_metadata = {}
        else:
            logger.sync_info(
                "Resuming from checkpoint", strategy=strategy.value, checkpoint=checkpoint
            )
            # Restore state from checkpoint: the rest is updated the way the run was started
            strategy = UpdateStrategy(checkpoint.get("strategy", strategy.value))
            force = force or bool(checkpoint.get("force"))
            if not sources:
                sources = checkpoint.get("sources_remaining")
            if not gene_ids:
                gene_ids = checkpoint.get("gene_ids")

        heartbeat: asyncio.Task[None] | None = None
        try:
            # Progress writes are throttled, so this session idles between them like the
            # per-source ones; RESET in the finally below before the caller pools it (#370)
            self.db.execute(text("SET idle_in_transaction_session_timeout = 0"))
            self.db.commit()

            # A resumed run is a new run: started_at is now, not the paused run's start
            self.progress_tracker.start(operation=f"Starting annotation update ({strategy.value})")
            self.progress_tracker.estimate_from_rate = False  # _publish sets a history-based one
            heartbeat = asyncio.create_task(self._beat())

            # Determine which sources to update
            logger.sync_debug("Getting sources to update...")
            # FULL and FORCED strategies should bypass is_update_due() checks
            effective_force = force or strategy in (UpdateStrategy.FULL, UpdateStrategy.FORCED)
            sources_to_update = await self._get_sources_to_update(sources, effective_force)
            self._sources_total = len(sources_to_update)
            self._todo = list(sources_to_update)
            self._expected = {
                name: (config or {}).get("last_run_seconds")
                for name, config in self.db.query(
                    AnnotationSource.source_name, AnnotationSource.config
                ).filter(AnnotationSource.source_name.in_(self._todo))
            }
            self.db.commit()  # end the read; this session must not idle in a transaction
            logger.sync_info(
                "Sources to update determined",
                sources_to_update=sources_to_update,
                count=len(sources_to_update),
            )

            # Get genes to update based on strategy
            logger.sync_debug("Getting genes to update...")
            genes_to_update = await self._get_genes_to_update(
                strategy, gene_ids, sources=sources_to_update
            )
            gene_left_out = (
                self.db.query(Gene.id)
                .filter(Gene.id.notin_([g.id for g in genes_to_update]))
                .first()
            )
            self._covers_all_genes = gene_left_out is None
            logger.sync_info(
                "Genes to update determined",
                gene_count=len(genes_to_update),
                first_5_genes=[g.approved_symbol for g in genes_to_update[:5]]
                if genes_to_update
                else [],
            )

            # Check if there's anything to update
            if not sources_to_update or not genes_to_update:
                logger.sync_warning(
                    "No sources or genes to update",
                    sources_count=len(sources_to_update),
                    genes_count=len(genes_to_update),
                )
                if self.progress_tracker:
                    self.progress_tracker.progress_record.progress_metadata = {}
                    self.progress_tracker.complete(operation="No updates needed")
                return {
                    "sources_updated": [],
                    "genes_updated": 0,
                    "errors": [],
                    "duration": 0,
                    "message": "No sources or genes to update",
                }

            logger.sync_info(
                "Starting annotation update",
                strategy=strategy.value,
                sources=sources_to_update,
                gene_count=len(genes_to_update),
            )

            # Run updates with parallel processing where possible
            results = {}
            errors = []
            sources_completed = []
            paused: list[str] = []  # sources left unstarted because an admin paused the run

            # Extract gene IDs upfront to avoid session conflicts in parallel processing
            gene_ids_to_update = [g.id for g in genes_to_update]

            async def run_alone(name: str) -> bool:
                """Run one source on its own session; True when it succeeded."""
                source_db = SessionLocal(expire_on_commit=False)
                try:
                    source_db.execute(text("SET idle_in_transaction_session_timeout = 0"))
                    source_db.commit()
                    results[name] = await self._update_source_with_session(
                        name, gene_ids_to_update, force, source_db
                    )
                    sources_completed.append(name)
                    return True
                except Exception as e:
                    source_db.rollback()
                    logger.sync_error(f"{name} update failed: {e}")
                    errors.append({"source": name, "error": str(e), "critical": name == "hgnc"})
                    return False
                finally:
                    _close_pipeline_session(source_db)
                    self._report(name, None)

            # A run stopped during HGNC, too, goes on as what it was started
            await self._save_checkpoint(
                {
                    "sources_remaining": list(sources_to_update),
                    "gene_ids": gene_ids_to_update,
                    "strategy": strategy.value,
                    "force": force,
                }
            )

            # Phase 1: HGNC must complete first (provides Ensembl IDs)
            log_resource_checkpoint("pipeline.phase1_start")
            if "hgnc" in sources_to_update:
                logger.sync_info("Processing HGNC first (dependency for other sources)")
                await run_alone("hgnc")
                sources_to_update.remove("hgnc")
                log_resource_checkpoint("pipeline.phase1_hgnc_done")

            # MONDO maps the disease IDs other sources store (HPO), so it runs last (#28)
            run_last = [s for s in ("mondo",) if s in sources_to_update]
            sources_to_update = [s for s in sources_to_update if s not in run_last]

            # Phase 2: Process remaining sources in parallel
            if sources_to_update or run_last:
                logger.sync_info(f"Processing {len(sources_to_update)} sources in parallel")
                # Save checkpoint before parallel processing
                await self._save_checkpoint(
                    {
                        "sources_remaining": sources_to_update + run_last,
                        "sources_completed": sources_completed,
                        "gene_ids": gene_ids_to_update,
                        "strategy": strategy.value,
                        "force": force,
                    }
                )

                parallel_results = await self._update_sources_parallel(
                    sources_to_update, gene_ids_to_update, force
                )

                for source_name, result in parallel_results.items():
                    if result.get("paused"):
                        paused.append(source_name)
                    elif "error" in result:
                        errors.append({"source": source_name, "error": result["error"]})
                    else:
                        results[source_name] = result
                        sources_completed.append(source_name)

            # Phase 3: sources that read other sources' stored annotations
            for name in run_last:
                if self._pause_requested():
                    paused.append(name)
                else:
                    await run_alone(name)

            # Refresh materialized view ONCE after all sources complete; a failed source may
            # have written part of its genes
            if results or errors:
                await self._refresh_materialized_view()

            # Update global percentiles for STRING PPI after batch completion
            if "string_ppi" in sources_completed:
                try:
                    from app.pipeline.tasks.percentile_updater import update_percentiles_for_source

                    await logger.info("Triggering STRING PPI global percentile recalculation")
                    refresh = await update_percentiles_for_source(self.db, "string_ppi")
                    await logger.info("STRING PPI percentile update done", status=refresh["status"])
                except Exception as e:
                    # Log but don't fail the pipeline
                    await logger.error(
                        f"Failed to update STRING PPI percentiles: {e}", exc_info=True
                    )

            # Calculate summary statistics
            end_time = datetime.utcnow()
            duration = (end_time - start_time).total_seconds()

            summary = {
                "strategy": strategy.value,
                "sources_updated": len(results),
                "genes_processed": len(genes_to_update),
                "duration_seconds": duration,
                "results_by_source": results,
                "errors": errors,
                "success": len(errors) == 0 and not paused,
            }

            if paused:
                # Stop here with a checkpoint; POST /progress/resume continues with the rest
                await self._save_checkpoint(
                    {
                        "sources_remaining": paused,
                        "sources_completed": sources_completed,
                        "gene_ids": gene_ids_to_update,
                        "strategy": strategy.value,
                        "force": force,
                    }
                )
                summary["status"] = "paused"
                summary["message"] = f"Paused with {len(paused)} sources left: {paused}"
                # Stopped for real now: a resume may start (pipeline_run_active)
                self.progress_tracker.progress_record.completed_at = datetime.now(timezone.utc)
                self.db.commit()
                logger.sync_info("Annotation update paused", sources_remaining=paused)
                return summary

            if self.progress_tracker:
                # The checkpoint has been consumed; a later fresh run must not resume it.
                self.progress_tracker.progress_record.progress_metadata = {}
                if errors and not results:
                    self.progress_tracker.error(
                        error_message=f"All annotation sources failed ({len(errors)} errors)"
                    )
                else:
                    self.progress_tracker.complete(
                        operation=f"Update completed in {duration:.1f} seconds"
                    )

            log_resource_checkpoint("pipeline.complete")
            logger.sync_info("Annotation update completed", **summary)

            # Log connection pool status at pipeline end
            try:
                pool_status = get_pool_status()
                logger.sync_info(
                    "Connection pool status at pipeline end",
                    checked_out=pool_status.get("checked_out"),
                    overflow=pool_status.get("overflow"),
                    total=pool_status.get("total"),
                )
            except Exception:
                pass

            return summary

        except Exception as e:
            logger.sync_error(f"Pipeline error: {str(e)}", strategy=strategy.value)

            if self.progress_tracker:
                self.progress_tracker.error(error_message=f"Pipeline failed: {str(e)}")

            raise
        finally:
            if heartbeat:
                heartbeat.cancel()
            try:
                self.db.execute(text("RESET idle_in_transaction_session_timeout"))
                self.db.commit()
            except Exception:
                self.db.invalidate()  # never pool a connection that may still carry the override

    async def _get_sources_to_update(
        self, requested_sources: list[str] | None, force: bool
    ) -> list[str]:
        """
        Determine which sources need updating.

        Args:
            requested_sources: Specific sources requested
            force: Force update regardless of schedule

        Returns:
            List of source names to update
        """
        if requested_sources:
            # Validate requested sources
            valid_sources = []
            for source in requested_sources:
                if source in self.sources:
                    valid_sources.append(source)
                else:
                    logger.sync_warning(f"Unknown source: {source}")
            return valid_sources

        # A source added in a release (e.g. mondo) has no row until it first runs (#28);
        # constructing it creates the row via _get_or_create_source.
        registered = {name for (name,) in self.db.query(AnnotationSource.source_name)}
        for name, source_class in self.sources.items():
            if name not in registered:
                source_class(self.db)

        # Get all active sources that need updating
        sources_to_update = []

        sources = self.db.query(AnnotationSource).filter(AnnotationSource.is_active.is_(True)).all()

        for source in sources:
            stale = self._stale_gene_ids(source.source_name)
            # ponytail: a gene the source can never rewrite (e.g. HPO bulk miss whose API
            # fallback fails) keeps it due every run; the post-run warning names such genes.
            if force or source.is_update_due() or (stale is not None and stale.first()):
                sources_to_update.append(source.source_name)

        # Ensure HGNC runs first as it provides Ensembl IDs needed by other sources
        priority_order = [
            "hgnc",
            "gnomad",
            "gtex",
            "descartes",
            "mpo_mgi",
            "string_ppi",
            "hpo",
            "clinvar",
            "ensembl",
            "uniprot",
        ]
        ordered_sources = []

        # Add sources in priority order
        for priority_source in priority_order:
            if priority_source in sources_to_update:
                ordered_sources.append(priority_source)

        # Add any remaining sources not in priority list
        for source in sources_to_update:
            if source not in ordered_sources:
                ordered_sources.append(source)

        return ordered_sources

    async def _get_genes_to_update(
        self,
        strategy: UpdateStrategy,
        gene_ids: list[int] | None,
        sources: list[str] | None = None,
    ) -> list[Gene]:
        """
        Get list of genes to update based on strategy.

        Prioritizes genes by clinical importance (evidence score) to ensure
        the most important genes get annotations first.

        Args:
            strategy: Update strategy
            gene_ids: Specific gene IDs if provided
            sources: Sources this run updates; only their stale annotations select genes

        Returns:
            List of Gene objects to update, ordered by importance
        """
        genes: list[Gene] = []

        if gene_ids:
            # Specific genes requested - simple query
            query = self.db.query(Gene).filter(Gene.id.in_(gene_ids))
            genes = list(query.order_by(Gene.id).all())
        elif strategy == UpdateStrategy.INCREMENTAL:
            # Get genes with incomplete annotations, ordered by clinical importance
            # Using SQLAlchemy ORM to avoid SQL errors
            from app.models.gene import GeneCuration

            # Get genes with fewer annotations than sources
            genes = list(
                self.db.query(Gene)
                .outerjoin(Gene.annotations)
                .group_by(Gene.id)
                .having(func.count(GeneAnnotation.id) < len(self.sources))
                .all()
            )

            # Plus genes whose stored payload predates the source's current method (#338)
            selected = {g.id for g in genes}
            stale_ids = {
                gene_id
                for name in sources or []
                if (stale := self._stale_gene_ids(name)) is not None
                for (gene_id,) in stale
            } - selected
            if stale_ids:
                genes += self.db.query(Gene).filter(Gene.id.in_(stale_ids)).all()

            # Get scores for prioritization using ORM
            gene_ids_for_scores = [g.id for g in genes]
            if gene_ids_for_scores:
                scores = (
                    self.db.query(GeneCuration.gene_id, GeneCuration.evidence_score)
                    .filter(GeneCuration.gene_id.in_(gene_ids_for_scores))
                    .all()
                )
                score_dict: dict[int, Any] = dict(scores)
            else:
                score_dict = {}

            # Sort by score (highest first), then by ID
            genes.sort(key=lambda g: (-score_dict.get(g.id, 0), g.id))
        elif strategy == UpdateStrategy.SELECTIVE:
            # SELECTIVE: Get all genes for selective source update
            # Similar to FULL but the source filtering happens in run_update
            logger.sync_info(
                "Using SELECTIVE strategy - all genes will be processed for specific sources"
            )

            # Use ORM to get genes with scores, avoiding SQL errors
            from app.models.gene import GeneCuration

            # Query genes with their scores using ORM
            genes_with_scores = (
                self.db.query(Gene, func.coalesce(GeneCuration.evidence_score, 0).label("score"))
                .outerjoin(GeneCuration, Gene.id == GeneCuration.gene_id)
                .order_by(func.coalesce(GeneCuration.evidence_score, 0).desc(), Gene.id)
                .all()
            )

            # Extract just the Gene objects - these are already Gene instances from ORM
            for gene, _score in genes_with_scores:
                genes.append(gene)  # type: ignore[arg-type]
        else:
            # FULL or FORCED - get all genes ordered by clinical importance
            # Use ORM to avoid SQL errors
            from app.models.gene import GeneCuration

            # Query all genes with their scores using ORM
            genes_with_scores = (
                self.db.query(Gene, func.coalesce(GeneCuration.evidence_score, 0).label("score"))
                .outerjoin(GeneCuration, Gene.id == GeneCuration.gene_id)
                .order_by(func.coalesce(GeneCuration.evidence_score, 0).desc(), Gene.id)
                .all()
            )

            # Extract just the Gene objects - these are already Gene instances from ORM
            for gene, _score in genes_with_scores:
                genes.append(gene)  # type: ignore[arg-type]

        logger.sync_info(
            "Genes selected for annotation update",
            strategy=strategy.value,
            total_genes=len(genes),
            top_5_genes=[g.approved_symbol for g in genes[:5]] if genes else [],
            prioritization="evidence_score",
        )

        return genes

    def _report(self, source_name: str, phase: str | None) -> None:
        """Publish "N/M sources done · source: phase" (phase None = that source finished).

        Parallel sources share one progress row, so each reports its phase here instead of
        overwriting the others' text and the percentage (sources done / sources total).
        """
        if phase is None:
            self._phases.pop(source_name, None)
            self._finished.add(source_name)
            self._sources_done += 1
        else:
            self._phases[source_name] = phase
            self._started.setdefault(source_name, time.monotonic())
        self._publish(force=phase is None)  # a finished source is a milestone: never throttle

    def _seconds_left(self) -> float | None:
        """Remaining seconds from each source's last duration; None without that history.

        HGNC and MONDO run alone, the rest up to 3 at a time (the semaphore), so the parallel
        part takes at least its longest source and at least a third of its total.
        """
        now = time.monotonic()
        alone, parallel = 0.0, []
        for name in self._todo:
            if name in self._finished:
                continue
            expected = self._expected.get(name)
            if expected is None:
                return None  # say nothing rather than guess
            left = max(expected - (now - self._started.get(name, now)), 0.0)
            if name in ("hgnc", "mondo"):
                alone += left
            else:
                parallel.append(left)
        return alone + (max(max(parallel), sum(parallel) / 3) if parallel else 0.0)

    def _publish(self, force: bool = False) -> None:
        """Write "N/M sources done · source: phase" and the time-remaining estimate."""
        if not self.progress_tracker:
            return
        running = ", ".join(f"{name}: {p}" for name, p in self._phases.items())
        done = f"{self._sources_done}/{self._sources_total} sources done"
        seconds = self._seconds_left()
        self.progress_tracker.progress_record.estimated_completion = (
            None if seconds is None else datetime.now(timezone.utc) + timedelta(seconds=seconds)
        )
        self.progress_tracker.update(
            current_item=self._sources_done,
            total_items=self._sources_total,
            operation=f"{done} · {running}" if running else done,
            force=force,
        )

    async def _beat(self) -> None:
        """Heartbeat for the run lock and the page, in every phase, until cancelled."""
        while True:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            try:
                self._publish(force=True)  # commits last_update_at and broadcasts
            except Exception as e:
                logger.sync_warning(f"Pipeline heartbeat failed: {e}")

    def _pause_requested(self) -> bool:
        """True once an admin paused this run (POST /progress/pause/annotation_pipeline)."""
        status = (
            self.db.query(DataSourceProgress.status)
            .filter_by(source_name=self.source_name)
            .scalar()
        )
        self.db.commit()  # end the read; this session must not idle in a transaction
        return bool(status == SourceStatus.paused)

    def _stale_gene_ids(self, source_name: str, db: Session | None = None) -> Any:
        """Query of gene IDs with an outdated annotation from this source; None without a hook."""
        source_class = self.sources.get(source_name)
        condition = source_class.stale_annotation_filter() if source_class else None
        if condition is None:
            return None
        return (
            (db or self.db)
            .query(GeneAnnotation.gene_id)
            .filter(GeneAnnotation.source == source_name, condition)
        )

    async def _save_checkpoint(self, state: dict) -> None:
        """Save pipeline checkpoint for resume capability."""
        try:
            progress = (
                self.db.query(DataSourceProgress)
                .filter_by(source_name="annotation_pipeline")
                .first()
            )

            if not progress:
                progress = DataSourceProgress(source_name="annotation_pipeline", status="running")
                self.db.add(progress)

            progress.progress_metadata = {
                "sources_remaining": state.get("sources_remaining", []),
                "sources_completed": state.get("sources_completed", []),
                "gene_ids": state.get("gene_ids", []),
                "batch_index": state.get("batch_index", 0),
                "strategy": state.get("strategy", "incremental"),
                "force": state.get("force", False),
                "timestamp": datetime.utcnow().isoformat(),
                "version": "2.0",
            }
            self.db.commit()
            logger.sync_debug("Checkpoint saved", state=state)
        except Exception as e:
            logger.sync_error(f"Failed to save checkpoint: {e}")
            self.db.rollback()

    async def _load_checkpoint(self) -> dict[str, Any] | None:
        """Load pipeline checkpoint if exists."""
        try:
            progress = (
                self.db.query(DataSourceProgress)
                .filter_by(source_name="annotation_pipeline")
                .first()
            )

            # Only paused or interrupted (running/failed) runs have work left to resume.
            resumable = (SourceStatus.paused, SourceStatus.running, SourceStatus.failed)
            if progress and progress.progress_metadata and progress.status in resumable:
                metadata: dict[str, Any] = dict(progress.progress_metadata)
                logger.sync_info(
                    "Checkpoint found",
                    sources_remaining=metadata.get("sources_remaining"),
                    sources_completed=metadata.get("sources_completed"),
                )
                return metadata
        except Exception as e:
            logger.sync_error(f"Failed to load checkpoint: {e}")
        return None

    def _recover_stale_lock(self, keep_checkpoint: bool = False) -> bool:
        """Reset a crashed run's 'running' row; True while another run is still active.

        A run is alive while it keeps committing progress (``last_update_at``); a row
        whose heartbeat is older than ``_STALE_LOCK_MINUTES`` is a crash left-over
        and is reset to ``idle`` so the pipeline cannot stay locked forever. Its checkpoint
        is dropped unless ``keep_checkpoint``: a resumed run that crashes again before its
        first own checkpoint must still be resumable.
        """
        try:
            if pipeline_run_active(self.db):
                logger.sync_warning(
                    "Annotation pipeline is already running; not starting a second run",
                    source_name=self.source_name,
                )
                return True

            progress = (
                self.db.query(DataSourceProgress).filter_by(source_name=self.source_name).first()
            )
            if progress and progress.status == SourceStatus.running:
                age_minutes = _heartbeat_age_minutes(progress)
                logger.sync_warning(
                    "Recovering stale pipeline lock from previous crash",
                    source_name=self.source_name,
                    heartbeat_age_minutes=round(age_minutes, 1),
                    last_operation=progress.current_operation,
                )
                progress.status = SourceStatus.idle
                progress.current_operation = None
                progress.error_message = "Auto-recovered: previous run stopped sending progress"
                if not keep_checkpoint:
                    progress.progress_metadata = {}
                self.db.commit()
        except Exception as e:
            logger.sync_error(f"Failed to check stale lock: {e}")
            self.db.rollback()
        return False

    async def _update_sources_parallel(
        self, sources: list[str], gene_ids: list[int], force: bool = False
    ) -> dict[str, Any]:
        """Update multiple sources with controlled parallelism.

        Each source gets its own dedicated SQLAlchemy session to prevent
        concurrent-commit errors on a shared session.  The orchestration
        session (self.db) is NOT used inside parallel tasks.

        Args:
            sources: List of source names to update
            gene_ids: List of gene IDs (not Gene objects) to avoid session conflicts
            force: Whether to force update existing annotations
        """
        results: dict[str, Any] = {}

        # Limit concurrent sources to respect API limits
        semaphore = asyncio.Semaphore(
            3
        )  # Allow 3 concurrent sources (pool_size=15, each source uses ~2-3 connections)

        async def rate_limited_update(source_name: str) -> tuple[str, dict]:
            """Update single source with its own isolated session."""
            async with semaphore:
                if self._pause_requested():
                    return (source_name, {"paused": True})
                source_db = SessionLocal(expire_on_commit=False)
                try:
                    # Disable idle-in-transaction timeout for long-running pipeline
                    source_db.execute(text("SET idle_in_transaction_session_timeout = 0"))
                    source_db.execute(text("SELECT 1"))
                    source_db.commit()

                    log_resource_checkpoint(f"source.{source_name}.start")
                    logger.sync_info(f"Starting parallel update for {source_name}")
                    result = await self._update_source_with_session(
                        source_name, gene_ids, force, source_db
                    )
                    return (source_name, result)
                except Exception as e:
                    source_db.rollback()
                    logger.sync_error(f"Error in parallel update for {source_name}: {e}")
                    return (source_name, {"error": str(e)})
                finally:
                    _close_pipeline_session(source_db)
                    self._report(source_name, None)

        # Create tasks for all sources
        tasks = [rate_limited_update(src) for src in sources]

        # Use gather with return_exceptions=True to handle failures independently
        parallel_results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results
        for result in parallel_results:
            if isinstance(result, Exception):
                logger.sync_error(f"Task failed with exception: {result}")
                continue
            if isinstance(result, tuple) and len(result) == 2:
                source_name, source_result = result
                results[source_name] = source_result

        return results

    async def _update_source_with_session(
        self,
        source_name: str,
        gene_ids: list[int],
        force: bool,
        source_db: Session,
    ) -> dict[str, Any]:
        """Run a single source update with a dedicated session.

        Uses the provided ``source_db`` session instead of ``self.db``,
        ensuring full isolation from other concurrent source updates.

        Args:
            source_name: Name of the annotation source to update
            gene_ids: List of gene IDs
            force: Whether to force update existing annotations
            source_db: Dedicated session for this source (caller manages lifecycle)
        """
        started = time.monotonic()
        logger.sync_info(
            f"Starting batch update for {source_name}",
            source_name=source_name,
            gene_count=len(gene_ids),
            force=force,
        )

        # Re-fetch genes using the source-local session
        genes = source_db.query(Gene).filter(Gene.id.in_(gene_ids)).all()
        source_db.commit()  # Release read lock before long fetch

        if len(genes) != len(gene_ids):
            logger.sync_warning(
                f"Gene count mismatch: requested {len(gene_ids)}, found {len(genes)}"
            )

        source_class = self.sources[source_name]
        source = source_class(source_db)  # Source gets the dedicated session
        try:
            source.batch_mode = True

            total_genes = len(genes)
            successful = 0
            failed = 0
            failed_genes: list[Gene] = []
            updated_ids: set[int] = set()

            # Phase 1: Batch fetch
            self._report(source_name, "fetching")

            batch_data: dict[int, dict[str, Any]] = {}
            fetch_failed = False
            try:
                batch_data = await source.fetch_batch(genes)
                if batch_data is None:
                    batch_data = {}
                log_resource_checkpoint(
                    f"source.{source_name}.fetch_done", extra={"fetched": len(batch_data)}
                )
                logger.sync_info(
                    f"Batch fetch complete for {source_name}",
                    fetched=len(batch_data),
                    total=total_genes,
                )
            except Exception as e:
                fetch_failed = True
                logger.sync_warning(
                    f"Batch fetch failed for {source_name}, falling back to per-gene: {e}",
                )

            # Phase 2: Bulk upsert using the source-local session
            if batch_data:
                self._report(source_name, f"writing {len(batch_data)}")

                # JSON-encoding and inserting thousands of rows must not block the event loop (#363);
                # source_db is only used by this coroutine, which waits for the thread.
                upsert_count = await run_to_end(
                    self._bulk_upsert_annotations_with_session,
                    source_name,
                    source.version,
                    batch_data,
                    source_db,
                )
                successful = upsert_count
                updated_ids.update(batch_data)
                log_resource_checkpoint(
                    f"source.{source_name}.upsert_done", extra={"upserted": upsert_count}
                )
                logger.sync_info(
                    f"Bulk upsert complete for {source_name}",
                    upserted=upsert_count,
                )

            source_db.commit()  # Release between phases

            # Dataset-level load errors (Descartes/Mondo/Ensembl/HPO) cannot succeed per gene
            load_error = (
                getattr(source, "_load_error", None)
                or getattr(source, "_bulk_load_error", None)
                or getattr(source, "_clinical_classifier_error", None)
            )
            if fetch_failed and load_error is not None:
                logger.sync_warning(
                    f"Skipping per-gene fallback and retries for {source_name} due to dataset load error: {load_error}"
                )
            else:
                # Phase 3: Per-gene fallback
                source._bypass_cache = force or fetch_failed
                missed_genes = [g for g in genes if g.id not in batch_data]
                if missed_genes:
                    logger.sync_info(
                        f"Per-gene fallback for {source_name}",
                        missed=len(missed_genes),
                    )
                    for i, gene in enumerate(missed_genes):
                        if i % 100 == 0:
                            self._report(source_name, f"per-gene {i}/{len(missed_genes)}")
                        try:
                            if await source.update_gene(gene):
                                successful += 1
                                updated_ids.add(gene.id)
                            else:
                                failed_genes.append(gene)
                                failed += 1
                        except Exception as e:
                            logger.sync_warning(f"Failed to update {gene.approved_symbol}: {e}")
                            failed_genes.append(gene)
                            failed += 1

                    try:
                        source_db.commit()
                    except Exception as e:
                        logger.sync_error(f"Fallback commit failed for {source_name}: {e}")
                        source_db.rollback()
                        raise  # same as the bulk path: fail the source, keep freshness (#294)

                # Phase 4: Retry failed genes
                if failed_genes:
                    logger.sync_info(f"Retrying {len(failed_genes)} failed genes with backoff")
                    retry_config = RetryConfig(
                        max_retries=3, initial_delay=2.0, exponential_base=2.0, max_delay=30.0
                    )

                    @retry_with_backoff(config=retry_config)
                    async def retry_gene(gene: Gene) -> bool:
                        return await source.update_gene(gene)

                    for gene in failed_genes:
                        try:
                            if await retry_gene(gene):
                                successful += 1
                                failed -= 1
                                updated_ids.add(gene.id)
                                logger.sync_info(f"Successfully retried {gene.approved_symbol}")
                        except Exception as e:
                            logger.sync_error(f"Failed to retry {gene.approved_symbol}: {e}")

            source.batch_mode = False

            # Values derived from all of the source's rows (STRING percentiles)
            finalize_batch = getattr(source, "finalize_batch", None)
            if finalize_batch and updated_ids:
                source_db.commit()
                await asyncio.to_thread(finalize_batch)

            # Clear caches in background using a dedicated session
            try:
                from app.core.cache_service import get_cache_service
                from app.services.network_analysis_service import network_service

                def clear_cache_sync() -> None:
                    thread_db = SessionLocal()
                    try:
                        # Drop in-process graphs too, else a stale graph is re-cached (#336).
                        # ponytail: a /build already in flight during this clear can still re-cache
                        # pre-update data for up to ~2 h (graph TTL, then a fresh response TTL on top);
                        # add a cache generation if refreshes get frequent.
                        network_service.clear_cache()
                        cache_service = get_cache_service(thread_db)
                        if cache_service:
                            cache_service.clear_namespace_sync(source_name.lower())
                            cache_service.clear_namespace_sync("annotations")
                            # Network/enrichment responses are built from annotations (#336)
                            cache_service.clear_namespace_sync("network_analysis")
                            # Gene-list clinical groups (genes.py HPO_CACHE_NAMESPACE, 1 h TTL)
                            cache_service.clear_namespace_sync("hpo_classifications")
                            logger.sync_debug(f"Cleared cache for {source_name}")
                    finally:
                        thread_db.close()

                loop = asyncio.get_event_loop()
                await loop.run_in_executor(get_thread_pool_executor(), clear_cache_sync)
            except Exception as e:
                logger.sync_debug(f"Cache clear failed: {e}")

            # An outage (fetch errored, or genes that had data now get none) fails the source and
            # keeps it due; genes the source simply has no data for must not (#360).
            missed_ids = {g.id for g in genes} - updated_ids
            if missed_ids:
                had_data = {
                    gene_id
                    for (gene_id,) in source_db.query(GeneAnnotation.gene_id).filter(
                        GeneAnnotation.source == source_name,
                        GeneAnnotation.gene_id.in_(missed_ids),
                    )
                }
                source_db.commit()
                lost = (
                    had_data | (missed_ids & getattr(source, "failed_gene_ids", set()))
                ) - getattr(source, "no_data_gene_ids", set())
                if not updated_ids and (fetch_failed or lost):
                    raise RuntimeError(f"{source_name}: 0/{total_genes} genes updated")
                expected = len(lost) + len(updated_ids)
                if len(lost) > _MAX_FAILED_GENE_RATIO * expected:
                    raise RuntimeError(
                        f"{source_name}: {len(lost)}/{expected} genes failed, "
                        f"more than the accepted {_MAX_FAILED_GENE_RATIO:.0%}; source stays due"
                    )

            source_record = source.source_record
            # Remembered for the next run's time-remaining estimate
            source_record.config = {
                **(source_record.config or {}),
                "last_run_seconds": round(time.monotonic() - started),
            }
            source_record.last_update = datetime.utcnow()
            # Advance even when no gene had data (else the source is due forever), but not after
            # a run over a subset: the other genes are still as old as before. Such a source is
            # retried by the daily run, and the weekly full run settles it.
            if self._covers_all_genes:
                source_record.next_update = datetime.utcnow() + timedelta(
                    days=source.cache_ttl_days
                )
            source_db.commit()

            stale = self._stale_gene_ids(source_name, source_db)
            stale_left = stale.count() if stale is not None else 0
            if stale_left:
                symbols = stale.join(Gene, Gene.id == GeneAnnotation.gene_id).with_entities(
                    Gene.approved_symbol
                )
                logger.sync_warning(
                    f"{source_name}: {stale_left} annotations still stale after the run",
                    genes=[symbol for (symbol,) in symbols.limit(20)],
                )
                source_db.commit()

            return {
                "successful": successful,
                "failed": failed,
                "total": total_genes,
                "recovery_attempted": len(failed_genes) > 0,
            }
        finally:
            if hasattr(source, "aclose"):
                await source.aclose()

    def _bulk_upsert_annotations_with_session(
        self,
        source_name: str,
        version: str | None,
        batch_data: dict[int, dict[str, Any]],
        db: Session,
    ) -> int:
        """Bulk upsert using a caller-provided session.

        Identical to ``_bulk_upsert_annotations`` but uses the passed ``db``
        session instead of ``self.db``.  This keeps each parallel source's
        writes fully isolated.

        Writes no ``annotation_history``; see BaseAnnotationSource._record_history for why.
        """
        if not batch_data:
            return 0

        now = datetime.utcnow()
        metadata_json = json.dumps({"retrieved_at": now.isoformat(), "batch_fetch": True})

        upserted = 0
        chunk_size = 1500  # Tuned from resource benchmarking (baseline ~1.2GB, peak ~2.2GB)
        items = list(batch_data.items())

        for chunk_start in range(0, len(items), chunk_size):
            chunk = items[chunk_start : chunk_start + chunk_size]

            values_clauses = []
            params: dict[str, Any] = {}
            for idx, (gene_id, annotations) in enumerate(chunk):
                values_clauses.append(
                    f"(:gene_id_{idx}, :source, :version, "
                    f"CAST(:annotations_{idx} AS jsonb), "
                    f"CAST(:metadata AS jsonb), :now, :now)"
                )
                params[f"gene_id_{idx}"] = gene_id
                params[f"annotations_{idx}"] = json.dumps(annotations)

            params["source"] = source_name
            params["version"] = version
            params["metadata"] = metadata_json
            params["now"] = now

            sql = text(
                f"INSERT INTO gene_annotations "
                f"(gene_id, source, version, annotations, source_metadata, "
                f"created_at, updated_at) VALUES {', '.join(values_clauses)} "
                f"ON CONFLICT ON CONSTRAINT unique_gene_source DO UPDATE SET "
                f"version = EXCLUDED.version, "
                f"annotations = EXCLUDED.annotations, "
                f"source_metadata = EXCLUDED.source_metadata, "
                f"updated_at = EXCLUDED.updated_at"
            )

            try:
                db.execute(sql, params)
                db.commit()
                upserted += len(chunk)
            except Exception as e:
                logger.sync_error(f"Bulk upsert failed for {source_name} chunk: {e}")
                db.rollback()
                # Fail the source so freshness is not advanced; committed chunks are
                # idempotently re-upserted on retry (#294).
                raise

        return upserted

    async def _refresh_materialized_view(self) -> bool:
        """Refresh all materialized views using a dedicated session.

        Uses a fresh SessionLocal() instead of self.db to avoid inheriting
        any poisoned state from the parallel source phase.
        """
        view_db = SessionLocal()
        try:
            from app.core.cache_service import get_cache_service

            def refresh_sync() -> bool:
                refreshed = refresh_score_views(view_db, (*SCORE_VIEWS, "gene_annotations_summary"))
                # A request since the per-source clears may have cached the old summary for hours
                get_cache_service(view_db).clear_namespace_sync("annotations")
                return refreshed

            return await run_to_end(refresh_sync)
        except Exception as e:
            logger.sync_error(f"Materialized view refresh failed: {e}")
            try:
                view_db.rollback()
            except Exception:
                pass
            return False
        finally:
            view_db.close()

    def check_source_status(self) -> list[dict[str, Any]]:
        """
        Check the status of all annotation sources. Blocking; run it off the event loop.

        Returns:
            List of source status dictionaries
        """
        sources = self.db.query(AnnotationSource).all()

        status_list = []
        for source in sources:
            stale = self._stale_gene_ids(source.source_name)
            stale_count = stale.count() if stale is not None else 0
            status = {
                "source": source.source_name,
                "display_name": source.display_name,
                "is_active": source.is_active,
                "last_update": source.last_update.isoformat() if source.last_update else None,
                "next_update": source.next_update.isoformat() if source.next_update else None,
                "update_due": source.is_update_due() or stale_count > 0,
                "update_frequency": source.update_frequency,
                "stale_annotation_count": stale_count,
            }

            # Get annotation count
            from app.models.gene_annotation import GeneAnnotation

            count = (
                self.db.query(GeneAnnotation)
                .filter(GeneAnnotation.source == source.source_name)
                .count()
            )
            status["annotation_count"] = count

            status_list.append(status)

        # Registered but never run (no row yet): due; the row is created by the next run (#28)
        registered = {s.source_name for s in sources}
        for name, source_class in self.sources.items():
            if name not in registered:
                status_list.append(
                    {
                        "source": name,
                        "display_name": source_class.display_name or name,
                        "is_active": True,
                        "last_update": None,
                        "next_update": None,
                        "update_due": True,
                        "update_frequency": None,
                        "stale_annotation_count": 0,
                        "annotation_count": 0,
                    }
                )

        return status_list

    async def validate_annotations(self, source: str | None = None) -> dict[str, Any]:
        """
        Validate existing annotations for consistency.

        Args:
            source: Specific source to validate (None = all)

        Returns:
            Validation results
        """
        return await run_to_end(self._validate_annotations_sync, source)

    def _validate_annotations_sync(self, source: str | None) -> dict[str, Any]:
        # Count and list in SQL: the payloads are ~100 MB and must not be loaded for this
        checks = {
            "hgnc": (
                "Missing NCBI Gene ID",
                func.coalesce(GeneAnnotation.annotations["ncbi_gene_id"].astext, "") == "",
            ),
            "gnomad": (
                "Missing pLI score",
                GeneAnnotation.annotations["pli"].astext.is_(None),
            ),
        }

        total = self.db.query(func.count(GeneAnnotation.id))
        if source:
            total = total.filter(GeneAnnotation.source == source)

        issues_found = 0
        issues: list[dict[str, Any]] = []
        for name, (issue, condition) in checks.items():
            if source and source != name:
                continue
            affected = self.db.query(GeneAnnotation.gene_id).filter(
                GeneAnnotation.source == name, condition
            )
            issues_found += affected.count()
            issues += [
                {"gene_id": gene_id, "source": name, "issue": issue}
                for (gene_id,) in affected.order_by(GeneAnnotation.gene_id).limit(100)
            ]

        total_annotations = total.scalar()
        self.db.commit()  # hand the connection back

        return {
            "total_annotations": total_annotations,
            "issues_found": issues_found,
            "issues": issues[:100],  # Limit to first 100 issues
        }
