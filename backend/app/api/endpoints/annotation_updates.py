"""POST/PUT/DELETE endpoints for gene annotations — write operations and pipeline management."""

import inspect
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db, release_connection
from app.core.dependencies import require_admin
from app.core.exceptions import GeneNotFoundError
from app.core.exceptions import ValidationError as DomainValidationError
from app.core.logging import get_logger
from app.core.rate_limit import LIMIT_PIPELINE, limiter
from app.db.safe_sql import refresh_materialized_view as safe_refresh_matview
from app.models.gene import Gene
from app.models.gene_annotation import AnnotationSource, GeneAnnotation
from app.models.user import User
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

router = APIRouter()
logger = get_logger(__name__)

# Source class mapping for single-gene updates
SOURCE_CLASSES: dict[str, type] = {
    "hgnc": HGNCAnnotationSource,
    "gnomad": GnomADAnnotationSource,
    "gtex": GTExAnnotationSource,
    "hpo": HPOAnnotationSource,
    "clinvar": ClinVarAnnotationSource,
    "string_ppi": StringPPIAnnotationSource,
    "ensembl": EnsemblAnnotationSource,
    "uniprot": UniProtAnnotationSource,
    "mpo_mgi": MPOMGIAnnotationSource,
    "descartes": DescartesAnnotationSource,
    "mondo": MondoAnnotationSource,
}


@router.post("/genes/{gene_id}/annotations/update", dependencies=[Depends(require_admin)])
async def update_gene_annotations(
    gene_id: int,
    background_tasks: BackgroundTasks,
    sources: list[str] = Query(
        ["hgnc", "gnomad", "gtex", "hpo", "clinvar", "string_ppi", "ensembl", "uniprot"],
        description="Sources to update",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Trigger annotation update for a specific gene.

    Args:
        gene_id: Gene database ID
        sources: Sources to update
        background_tasks: FastAPI background tasks
        db: Database session
        current_user: Admin user

    Returns:
        Update status
    """
    await logger.info(
        "Admin action: Gene annotation update triggered",
        user_id=current_user.id,
        username=current_user.username,
        gene_id=gene_id,
        sources=sources,
    )

    # The response and the background fetches must not hold the read transaction (#249)
    def gene_exists() -> bool:
        found = db.query(Gene.id).filter(Gene.id == gene_id).first() is not None
        release_connection(db)
        return found

    if not await run_in_threadpool(gene_exists):
        raise GeneNotFoundError(gene_id)

    # Schedule annotation updates for requested sources
    for source_name in sources:
        source_class = SOURCE_CLASSES.get(source_name)
        if source_class:
            background_tasks.add_task(_update_single_source, gene_id, source_name, source_class)

    return {
        "status": "update_scheduled",
        "gene_id": gene_id,
        "sources": sources,
        "message": f"Annotation update scheduled for {len(sources)} sources",
    }


async def _update_single_source(gene_id: int, source_name: str, source_class: type) -> None:
    """Update a single annotation source for a gene."""
    from app.core.cache_service import get_cache_service
    from app.core.database import SessionLocal

    db = SessionLocal()
    source_instance = None
    try:
        gene = db.query(Gene).filter(Gene.id == gene_id).first()
        if not gene:
            await logger.warning(
                f"Gene not found for {source_name} update",
                gene_id=gene_id,
            )
            return

        source_instance = source_class(db)
        success = await source_instance.update_gene(gene)

        if success:
            # Invalidate exact cache keys for this gene
            cache_service = get_cache_service(db)
            await cache_service.delete(f"{gene_id}:all", namespace="annotations")
            await cache_service.delete(f"{gene_id}:{source_name}", namespace="annotations")
            await cache_service.delete(f"summary:{gene_id}", namespace="annotations")

            await logger.info(
                f"{source_name} annotation updated for gene",
                gene_symbol=gene.approved_symbol,
            )
        else:
            await logger.warning(
                f"Failed to update {source_name} annotation",
                gene_symbol=gene.approved_symbol,
            )
    except Exception as e:
        db.rollback()
        await logger.error(
            f"Error updating {source_name} annotation: {str(e)}",
            gene_id=gene_id,
        )
    finally:
        try:
            aclose = getattr(source_instance, "aclose", None)
            if callable(aclose):
                close_result = aclose()
                if inspect.isawaitable(close_result):
                    await close_result
        finally:
            db.close()


@router.post("/refresh-view", dependencies=[Depends(require_admin)])
async def refresh_materialized_view(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, str]:
    """
    Refresh the gene_annotations_summary materialized view.

    Args:
        db: Database session

    Returns:
        Status message
    """
    await logger.info(
        "Admin action: Materialized view refresh triggered",
        user_id=current_user.id,
        username=current_user.username,
    )

    views_to_refresh = ["gene_scores", "gene_annotations_summary"]
    results = []

    def refresh(view_name: str) -> str:
        try:
            safe_refresh_matview(db, view_name, True)
            return f"{view_name}: refreshed concurrently"
        except Exception:
            db.rollback()
            try:
                safe_refresh_matview(db, view_name, False)
                return f"{view_name}: refreshed (non-concurrent)"
            except Exception as e2:
                raise HTTPException(
                    status_code=500, detail=f"Failed to refresh {view_name}: {str(e2)}"
                ) from e2

    for view_name in views_to_refresh:
        results.append(await run_in_threadpool(refresh, view_name))

    from app.core.cache_service import get_cache_service

    # /annotations/summary is served from this view and cached for hours
    await get_cache_service(db).clear_namespace("annotations")

    return {"status": "success", "message": "; ".join(results)}


# Pipeline Management Endpoints


def _refuse_if_pipeline_running(db: Session) -> None:
    """409 while an annotation run is active, so a second run never starts next to it (#359)."""
    from app.pipeline.annotation_pipeline import pipeline_run_active

    active = pipeline_run_active(db)
    release_connection(db)
    if active:
        raise HTTPException(status_code=409, detail="An annotation update is already running")


@router.post("/pipeline/update", dependencies=[Depends(require_admin)])
@limiter.limit(LIMIT_PIPELINE)
async def trigger_pipeline_update(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    strategy: str = Query(
        "incremental", description="Update strategy: full, incremental, forced, selective"
    ),
    sources: list[str] | None = Query(None, description="Specific sources to update"),
    gene_ids: list[int] | None = Query(None, description="Specific gene IDs to update"),
    force: bool = Query(False, description="Force update regardless of TTL"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Trigger annotation pipeline update.

    Accepts parameters as query params OR JSON body (body takes precedence).

    Args:
        strategy: Update strategy to use
        sources: Optional list of sources to update
        gene_ids: Optional list of gene IDs to update
        force: Force update regardless of schedule
        background_tasks: FastAPI background tasks
        db: Database session

    Returns:
        Update task information
    """
    # Accept JSON body parameters (body takes precedence over query params)
    try:
        body = await request.json()
    except Exception:
        body = {}

    if body.get("strategy"):
        raw_strategy = body["strategy"]
        if not isinstance(raw_strategy, str):
            raise DomainValidationError(
                field="strategy",
                reason="strategy must be a string",
            )
        strategy = raw_strategy
    if body.get("sources") is not None:
        raw_sources = body["sources"]
        if not isinstance(raw_sources, list) or not all(isinstance(s, str) for s in raw_sources):
            raise DomainValidationError(
                field="sources",
                reason="sources must be a list of strings",
            )
        sources = raw_sources
    if body.get("gene_ids") is not None:
        raw_gene_ids = body["gene_ids"]
        if not isinstance(raw_gene_ids, list):
            raise DomainValidationError(
                field="gene_ids",
                reason="gene_ids must be a list of integers",
            )
        try:
            gene_ids = [int(gid) for gid in raw_gene_ids]
        except (TypeError, ValueError) as e:
            raise DomainValidationError(
                field="gene_ids",
                reason="gene_ids must be a list of integers",
            ) from e
    if body.get("force") is not None:
        raw_force = body["force"]
        if not isinstance(raw_force, bool):
            raise DomainValidationError(
                field="force",
                reason="force must be a boolean",
            )
        force = raw_force

    await logger.info(
        "Admin action: Pipeline update triggered",
        user_id=current_user.id,
        username=current_user.username,
        strategy=strategy,
        sources=sources,
        force=force,
    )

    from app.pipeline.annotation_pipeline import UpdateStrategy

    await run_in_threadpool(_refuse_if_pipeline_running, db)

    # Validate strategy
    try:
        update_strategy = UpdateStrategy(strategy)
    except ValueError as e:
        raise DomainValidationError(
            field="strategy",
            reason=f"Invalid strategy. Must be one of: {[s.value for s in UpdateStrategy]}",
        ) from e

    # Generate task ID
    task_id = str(uuid.uuid4())

    # Schedule background update
    background_tasks.add_task(
        _run_pipeline_update, update_strategy, sources, gene_ids, force, task_id
    )

    return {
        "task_id": task_id,
        "status": "scheduled",
        "strategy": strategy,
        "sources": sources,
        "gene_count": len(gene_ids) if gene_ids else "all",
        "force": force,
        "message": "Pipeline update scheduled. Use task_id to track progress.",
    }


@router.post("/pipeline/update-failed", dependencies=[Depends(require_admin)])
@limiter.limit(LIMIT_PIPELINE)
def update_failed_annotations(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    sources: list[str] | None = Query(None, description="Specific sources to retry"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Retry annotations for genes that failed in the last pipeline run.

    Args:
        sources: Optional list of sources to filter failed genes
        db: Database session

    Returns:
        Update result with count of genes being retried
    """
    from app.pipeline.annotation_pipeline import UpdateStrategy

    logger.sync_info(
        "Admin action: Failed annotations update requested",
        user_id=current_user.id,
        username=current_user.username,
        sources=sources,
    )
    logger.sync_info("Failed annotations update requested", sources=sources)
    _refuse_if_pipeline_running(db)

    from sqlalchemy import exists

    # Genes without any annotation (gene_curations.evidence_score is never set, so it
    # cannot filter here: #366)
    failed_query = db.query(Gene).filter(~exists().where(GeneAnnotation.gene_id == Gene.id))

    failed_genes = failed_query.limit(50).all()  # Limit to 50 genes at a time
    # End the read: this session is held until the background run ends (#249)
    release_connection(db)

    if not failed_genes:
        logger.sync_info("No failed genes found to retry")
        return {"message": "No failed genes to retry", "count": 0, "status": "completed"}

    failed_gene_ids = [g.id for g in failed_genes]

    # Generate task ID
    task_id = str(uuid.uuid4())

    # Schedule background update
    background_tasks.add_task(
        _run_pipeline_update,
        UpdateStrategy.INCREMENTAL,
        sources,
        failed_gene_ids,
        False,  # force
        task_id,
    )

    logger.sync_info(
        "Failed annotations update scheduled", gene_count=len(failed_genes), task_id=task_id
    )

    return {
        "task_id": task_id,
        "status": "scheduled",
        "message": f"Scheduled retry for {len(failed_genes)} failed genes",
        "count": len(failed_genes),
        "gene_ids": failed_gene_ids[:10],  # First 10 for preview
    }


@router.post("/pipeline/update-new", dependencies=[Depends(require_admin)])
@limiter.limit(LIMIT_PIPELINE)
def update_new_genes(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    days_back: int = Query(
        7, ge=1, le=365, description="Number of days to look back for new genes"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Process genes added recently without annotations.

    Args:
        days_back: Number of days to look back for new genes
        db: Database session

    Returns:
        Update result with count of new genes being processed
    """
    from app.pipeline.annotation_pipeline import UpdateStrategy

    logger.sync_info(
        "Admin action: New genes update requested",
        user_id=current_user.id,
        username=current_user.username,
        days_back=days_back,
    )
    logger.sync_info("New genes update requested", days_back=days_back)
    _refuse_if_pipeline_running(db)

    # Query genes without annotations, ordered by clinical importance
    from app.models.gene import GeneCuration

    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)

    new_genes = (
        db.query(Gene)
        .outerjoin(GeneAnnotation, Gene.id == GeneAnnotation.gene_id)
        .outerjoin(GeneCuration, Gene.id == GeneCuration.gene_id)
        .filter(GeneAnnotation.id.is_(None), Gene.created_at >= cutoff)
        .order_by(func.coalesce(GeneCuration.evidence_score, 0).desc(), Gene.id)
        .all()
    )
    # End the read: this session is held until the background run ends (#249)
    release_connection(db)

    # If no genes found, return early
    if not new_genes:
        logger.sync_info("No new genes without annotations found")
        return {"message": "No new genes found", "count": 0, "status": "completed"}

    new_gene_ids = [g.id for g in new_genes]

    # Generate task ID
    task_id = str(uuid.uuid4())

    # Schedule background update
    background_tasks.add_task(
        _run_pipeline_update,
        UpdateStrategy.FULL,
        None,  # sources
        new_gene_ids,
        False,  # force
        task_id,
    )

    logger.sync_info("New genes update scheduled", gene_count=len(new_genes), task_id=task_id)

    return {
        "task_id": task_id,
        "status": "scheduled",
        "message": f"Scheduled processing for {len(new_genes)} new genes",
        "count": len(new_genes),
        "gene_ids": new_gene_ids[:10],  # First 10 for preview
    }


@router.post("/pipeline/update-missing/{source_name}", dependencies=[Depends(require_admin)])
@limiter.limit(LIMIT_PIPELINE)
def update_missing_source(
    request: Request,
    response: Response,
    source_name: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Update genes missing annotations from specific source.

    Args:
        source_name: Name of the annotation source
        db: Database session

    Returns:
        Update result with count of genes being updated
    """
    logger.sync_info(
        "Admin action: Missing source update requested",
        user_id=current_user.id,
        username=current_user.username,
        source=source_name,
    )
    logger.sync_info("Missing source update requested", source=source_name)
    _refuse_if_pipeline_running(db)

    # Validate source exists
    source = db.query(AnnotationSource).filter_by(source_name=source_name, is_active=True).first()

    if not source:
        raise GeneNotFoundError(source_name)

    # Generate task ID
    task_id = str(uuid.uuid4())

    # Schedule background update - the heavy query will be done in the background
    background_tasks.add_task(_run_missing_source_update, source_name, task_id)

    logger.sync_info(f"{source_name} missing update scheduled", task_id=task_id)

    # End the read: this session is held until the background run ends (#249)
    release_connection(db)

    return {
        "task_id": task_id,
        "status": "scheduled",
        "message": f"Scheduled update for genes missing {source_name} annotations",
        "source": source_name,
        "description": "Finding and updating genes without this source's annotations",
    }


@router.post("/pipeline/validate", dependencies=[Depends(require_admin)])
async def validate_annotations(
    source: str | None = Query(None, description="Specific source to validate"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Validate annotation data consistency.

    Args:
        source: Optional source to validate
        db: Database session

    Returns:
        Validation results
    """
    from app.pipeline.annotation_pipeline import AnnotationPipeline

    pipeline = AnnotationPipeline(db)
    results = await pipeline.validate_annotations(source)

    return results


@router.post("/scheduler/trigger/{job_id}", dependencies=[Depends(require_admin)])
@limiter.limit(LIMIT_PIPELINE)
async def trigger_scheduled_job(
    request: Request,
    response: Response,
    job_id: str,
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Manually trigger a scheduled job.

    Args:
        job_id: ID of the job to trigger

    Returns:
        Trigger status
    """
    await logger.info(
        "Admin action: Scheduled job triggered",
        user_id=current_user.id,
        username=current_user.username,
        job_id=job_id,
    )

    from app.core.scheduler import annotation_scheduler

    success = annotation_scheduler.trigger_job(job_id)

    if success:
        return {
            "status": "triggered",
            "job_id": job_id,
            "message": f"Job {job_id} has been triggered",
        }
    else:
        raise GeneNotFoundError(job_id)


@router.delete("/reset")
def reset_gene_annotations(
    background_tasks: BackgroundTasks,
    source: str | None = None,
    gene_ids: list[int] | None = Query(None),  # without Query() FastAPI reads a body (#361)
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Reset/clear gene annotations from the database.

    This endpoint allows administrators to clear annotation data, optionally filtered
    by source and/or specific gene IDs.

    Args:
        source: Optional source name to filter deletions
        gene_ids: Optional list of gene IDs to limit the reset
        background_tasks: FastAPI background tasks
        db: Database session
        current_user: Current authenticated user (must be admin)

    Returns:
        Dictionary with deletion confirmation and statistics
    """
    _refuse_if_pipeline_running(db)

    task_id = str(uuid.uuid4())

    logger.sync_warning(
        "Gene annotation reset requested",
        task_id=task_id,
        user_id=current_user.id if current_user else None,
        source=source,
        gene_ids_count=len(gene_ids) if gene_ids else None,
    )

    # Run the actual reset in the background
    background_tasks.add_task(
        _run_annotation_reset,
        source=source,
        gene_ids=gene_ids,
        task_id=task_id,
        user_id=current_user.id if current_user else None,
    )

    return {
        "status": "accepted",
        "task_id": task_id,
        "message": f"Annotation reset initiated for {source or 'all sources'}",
        "affected_genes": len(gene_ids) if gene_ids else "all",
    }


# Background task helpers


async def _run_pipeline_update(
    strategy: Any,
    sources: list[str] | None,
    gene_ids: list[int] | None,
    force: bool,
    task_id: str,
) -> None:
    """Background task to run pipeline update."""
    await logger.info(
        "Background pipeline update started",
        task_id=task_id,
        strategy=strategy.value if hasattr(strategy, "value") else strategy,
        sources=sources,
        gene_ids=gene_ids[:5] if gene_ids else None,
        force=force,
    )

    from app.core.database import SessionLocal
    from app.pipeline.annotation_pipeline import AnnotationPipeline

    # Create new database session for background task
    db = SessionLocal()

    try:
        await logger.debug("Creating AnnotationPipeline instance", task_id=task_id)
        pipeline = AnnotationPipeline(db)

        await logger.debug("Starting pipeline.run_update", task_id=task_id)
        results = await pipeline.run_update(
            strategy=strategy, sources=sources, gene_ids=gene_ids, force=force, task_id=task_id
        )

        await logger.info(
            "Pipeline update completed",
            task_id=task_id,
            results=results,
            sources_updated=results.get("sources_updated", []),
            genes_updated=results.get("genes_updated", 0),
        )
    except Exception as e:
        import traceback

        await logger.error(
            f"Pipeline update failed: {str(e)}",
            task_id=task_id,
            error_type=type(e).__name__,
            traceback=traceback.format_exc(),
        )
    finally:
        db.close()
        await logger.debug("Database session closed", task_id=task_id)


async def _run_missing_source_update(source_name: str, task_id: str) -> None:
    """Background task to update genes missing a specific source."""
    await logger.info(
        "Background missing source update started", task_id=task_id, source=source_name
    )

    from sqlalchemy import exists

    from app.core.database import SessionLocal
    from app.pipeline.annotation_pipeline import AnnotationPipeline, UpdateStrategy

    # Create new database session for background task
    db = SessionLocal()

    try:
        # Find genes without this source's annotations
        genes_with_source_subq = exists().where(
            GeneAnnotation.gene_id == Gene.id, GeneAnnotation.source == source_name
        )

        # Order by evidence_score DESC to prioritize clinically important genes
        from app.models.gene import GeneCuration

        missing_genes = await run_in_threadpool(
            db.query(Gene)
            .outerjoin(GeneCuration, Gene.id == GeneCuration.gene_id)
            .filter(~genes_with_source_subq)
            .order_by(func.coalesce(GeneCuration.evidence_score, 0).desc(), Gene.id)
            .all
        )

        if not missing_genes:
            await logger.info(f"All genes have {source_name} annotations", task_id=task_id)
            return

        await logger.info(
            f"Found {len(missing_genes)} genes missing {source_name}", task_id=task_id
        )

        # Create pipeline instance and run update
        pipeline = AnnotationPipeline(db)
        results = await pipeline.run_update(
            strategy=UpdateStrategy.SELECTIVE,
            sources=[source_name],
            gene_ids=[g.id for g in missing_genes],
            force=False,
            task_id=task_id,
        )

        await logger.info(
            f"Missing source update completed for {source_name}",
            task_id=task_id,
            gene_count=len(missing_genes),
            results=results,
        )
    except Exception as e:
        import traceback

        await logger.error(
            f"Missing source update failed for {source_name}: {str(e)}",
            task_id=task_id,
            error_type=type(e).__name__,
            traceback=traceback.format_exc(),
        )
    finally:
        db.close()
        await logger.debug("Database session closed", task_id=task_id)


async def _run_annotation_reset(
    source: str | None, gene_ids: list[int] | None, task_id: str, user_id: int | None
) -> None:
    """Background task to reset gene annotations."""
    from app.core.database import SessionLocal

    db = SessionLocal()

    try:
        await logger.info(
            "Starting annotation reset",
            task_id=task_id,
            source=source,
            gene_ids_count=len(gene_ids) if gene_ids else None,
        )

        def delete_annotations() -> int:
            # Build the query
            query = db.query(GeneAnnotation)

            # Apply filters
            if source:
                query = query.filter(GeneAnnotation.source == source)
            if gene_ids:
                query = query.filter(GeneAnnotation.gene_id.in_(gene_ids))

            # Count before deletion for logging
            count_before = query.count()

            # Perform the deletion
            query.delete(synchronize_session=False)
            # The next incremental run must refetch what was deleted, not wait for the TTL (#370)
            due = db.query(AnnotationSource)
            if source:
                due = due.filter(AnnotationSource.source_name == source)
            due.update({AnnotationSource.next_update: func.now()}, synchronize_session=False)
            db.commit()
            return count_before

        count_before = await run_in_threadpool(delete_annotations)

        from app.pipeline.annotation_pipeline import AnnotationPipeline

        await AnnotationPipeline(db)._refresh_materialized_view()  # drop deleted rows from views

        # Clear cache for affected data
        from app.core.cache_service import get_cache_service

        cache = get_cache_service(db)

        # Clear annotation cache namespace
        await cache.clear_namespace("annotations")

        await logger.info(
            "Annotation reset completed",
            task_id=task_id,
            user_id=user_id,
            source=source,
            deleted_count=count_before,
            gene_ids_count=len(gene_ids) if gene_ids else None,
        )

    except Exception as e:
        import traceback

        await logger.error(
            f"Annotation reset failed: {str(e)}",
            task_id=task_id,
            user_id=user_id,
            error_type=type(e).__name__,
            traceback=traceback.format_exc(),
        )
        raise
    finally:
        db.close()
