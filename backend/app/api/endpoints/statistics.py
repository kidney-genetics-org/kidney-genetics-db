"""
Statistics API endpoints
"""

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db, reject_nul_bytes
from app.core.database import SessionLocal
from app.core.exceptions import ValidationError
from app.core.rate_limit import LIMIT_STATISTICS, limiter
from app.core.responses import ResponseBuilder
from app.crud.statistics import statistics_crud

router = APIRouter(dependencies=[Depends(reject_nul_bytes)])

_VALID_TIERS = (
    "comprehensive_support",
    "multi_source_support",
    "established_support",
    "preliminary_evidence",
    "minimal_evidence",
)


def _parse_filter_tiers(filter_tier: str | None) -> list[str] | None:
    if not filter_tier:
        return None
    requested_tiers = [t.strip() for t in filter_tier.split(",") if t.strip()]
    invalid_tiers = [t for t in requested_tiers if t not in _VALID_TIERS]
    if invalid_tiers:
        raise ValidationError(
            field="filter[tier]",
            reason=f"Invalid tier(s): {', '.join(invalid_tiers)}. Must be one of: {', '.join(_VALID_TIERS)}",
        )
    return requested_tiers


@router.get("/source-overlaps")
@limiter.limit(LIMIT_STATISTICS)
async def get_source_overlaps(
    request: Request,
    response: Response,
    sources: list[str] | None = Query(
        None, description="Specific source names to include in analysis"
    ),
    hide_zero_scores: bool = Query(
        True,
        alias="filter[hide_zero_scores]",
        description="Hide genes with percentage_score = 0 (default: true, matching /genes endpoint)",
    ),
    filter_tier: str | None = Query(
        None,
        alias="filter[tier]",
        description="Filter by evidence tier (comma-separated for multiple: comprehensive_support,multi_source_support,established_support,preliminary_evidence,minimal_evidence)",
    ),
    detail: bool = Query(False, description="Include full gene lists in intersections"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Get gene intersections between data sources for UpSet plot visualization.

    Args:
        sources: Optional list of source names to filter analysis (e.g., ['PanelApp', 'ClinGen'])
                If None, includes all available sources.
        hide_zero_scores: Hide genes with insufficient evidence (default: True)
        filter_tier: Optional comma-separated evidence tiers (e.g., "comprehensive_support,multi_source_support")

    Returns data optimized for UpSet.js library with sets and intersections.
    """
    start_time = time.time()

    requested_tiers = _parse_filter_tiers(filter_tier)

    overlap_data = await run_in_threadpool(
        statistics_crud.get_source_overlaps,
        db,
        selected_sources=sources,
        hide_zero_scores=hide_zero_scores,
        filter_tiers=requested_tiers,
        include_genes=detail,
    )

    query_duration_ms = round((time.time() - start_time) * 1000, 2)

    return ResponseBuilder.build_success_response(
        data=overlap_data,
        meta={
            "description": "Gene intersections between data sources for UpSet plot visualization",
            "query_duration_ms": query_duration_ms,
            "data_version": datetime.now(timezone.utc).strftime("%Y%m%d"),
            "visualization_type": "upset_plot",
            "hide_zero_scores": hide_zero_scores,
        },
    )


@router.get("/source-distributions")
@limiter.limit(LIMIT_STATISTICS)
async def get_source_distributions(
    request: Request,
    response: Response,
    hide_zero_scores: bool = Query(
        True,
        alias="filter[hide_zero_scores]",
        description="Hide genes with percentage_score = 0 (default: true, matching /genes endpoint)",
    ),
    filter_tier: str | None = Query(
        None,
        alias="filter[tier]",
        description="Filter by evidence tier (comma-separated for multiple: comprehensive_support,multi_source_support,established_support,preliminary_evidence,minimal_evidence)",
    ),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Get source count distributions for bar chart visualizations.

    Returns distribution data showing how many genes appear in X number of
    panels/publications/evidence items for each source.

    Args:
        hide_zero_scores: Hide genes with insufficient evidence (default: True)
        filter_tier: Optional comma-separated evidence tiers (e.g., "comprehensive_support,multi_source_support")
    """
    start_time = time.time()

    requested_tiers = _parse_filter_tiers(filter_tier)

    distribution_data = await run_in_threadpool(
        statistics_crud.get_source_distributions,
        db,
        hide_zero_scores=hide_zero_scores,
        filter_tiers=requested_tiers,
    )

    query_duration_ms = round((time.time() - start_time) * 1000, 2)

    return ResponseBuilder.build_success_response(
        data=distribution_data,
        meta={
            "description": "Source count distributions for bar chart visualization",
            "query_duration_ms": query_duration_ms,
            "data_version": datetime.now(timezone.utc).strftime("%Y%m%d"),
            "visualization_type": "bar_charts",
            "source_count": len(distribution_data),
            "hide_zero_scores": hide_zero_scores,
        },
    )


@router.get("/evidence-composition")
@limiter.limit(LIMIT_STATISTICS)
async def get_evidence_composition(
    request: Request,
    response: Response,
    hide_zero_scores: bool = Query(
        True,
        alias="filter[hide_zero_scores]",
        description="Hide genes with percentage_score = 0 (default: true, matching /genes endpoint)",
    ),
    filter_tier: str | None = Query(
        None,
        alias="filter[tier]",
        description="Filter by evidence tier (comma-separated for multiple: comprehensive_support,multi_source_support,established_support,preliminary_evidence,minimal_evidence)",
    ),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Get evidence quality and composition analysis.

    Uses actual evidence_tier column from gene_scores view, matching /genes endpoint behavior.
    By default excludes genes with insufficient evidence (percentage_score = 0).

    Returns breakdown of evidence tiers, source contribution weights,
    and coverage statistics for comprehensive analysis.

    Args:
        hide_zero_scores: Hide genes with insufficient evidence (default: True)
        filter_tier: Optional comma-separated evidence tiers (e.g., "comprehensive_support,multi_source_support")
    """
    start_time = time.time()

    requested_tiers = _parse_filter_tiers(filter_tier)

    composition_data = await run_in_threadpool(
        statistics_crud.get_evidence_composition,
        db,
        filter_tiers=requested_tiers,
        hide_zero_scores=hide_zero_scores,
    )

    query_duration_ms = round((time.time() - start_time) * 1000, 2)

    return ResponseBuilder.build_success_response(
        data=composition_data,
        meta={
            "description": "Evidence quality and composition analysis using actual evidence tiers",
            "query_duration_ms": query_duration_ms,
            "data_version": datetime.now(timezone.utc).strftime("%Y%m%d"),
            "visualization_type": "composition_analysis",
            "filter_tiers": requested_tiers,
            "hide_zero_scores": hide_zero_scores,
        },
    )


@router.get("/summary")
@limiter.limit(LIMIT_STATISTICS)
async def get_statistics_summary(request: Request, response: Response) -> dict[str, Any]:
    """
    Get summary statistics for dashboard overview.

    Returns high-level statistics combining key metrics from all analyses
    for use in dashboard summary cards and quick insights.
    """
    start_time = time.time()

    # Run all heavy queries in parallel with separate sessions
    def _get_overlaps() -> dict[str, Any]:
        with SessionLocal() as s:
            return statistics_crud.get_source_overlaps(s, include_genes=False)

    def _get_composition() -> dict[str, Any]:
        with SessionLocal() as s:
            return statistics_crud.get_evidence_composition(s)

    def _get_distributions() -> dict[str, Any]:
        with SessionLocal() as s:
            return statistics_crud.get_source_distributions(s)

    def _get_pairwise_overlaps() -> list[dict[str, Any]]:
        with SessionLocal() as s:
            return statistics_crud.get_pairwise_overlaps_from_view(s)

    overlap_data, composition_data, distribution_data, pairwise_overlaps = await asyncio.gather(
        run_in_threadpool(_get_overlaps),
        run_in_threadpool(_get_composition),
        run_in_threadpool(_get_distributions),
        run_in_threadpool(_get_pairwise_overlaps),
    )

    single_source_genes = overlap_data["overlap_statistics"]["single_source_genes"]

    # Extract key summary metrics
    summary = {
        "overview": {
            "total_genes": overlap_data["total_unique_genes"],
            "active_sources": len(overlap_data["sets"]),
            "total_intersections": len(overlap_data["intersections"]),
            "genes_in_all_sources": overlap_data["overlap_statistics"]["genes_in_all_sources"],
        },
        "quality": {
            "avg_sources_per_gene": composition_data["summary_statistics"]["avg_sources_per_gene"],
            "total_evidence_records": composition_data["summary_statistics"][
                "total_evidence_records"
            ],
            "high_confidence_genes": sum(
                item["gene_count"]
                for item in composition_data["evidence_quality_distribution"]
                if item.get("tier_label", "").startswith("Comprehensive")
                or item.get("tier_label", "").startswith("Multi-Source")
            ),
        },
        "coverage": {
            "single_source_genes": single_source_genes,
            "multi_source_genes": overlap_data["total_unique_genes"] - single_source_genes,
            "source_distribution_variety": len(distribution_data),
        },
        "pairwise_overlaps": pairwise_overlaps,
    }

    query_duration_ms = round((time.time() - start_time) * 1000, 2)

    return ResponseBuilder.build_success_response(
        data=summary,
        meta={
            "description": "Summary statistics for dashboard overview",
            "query_duration_ms": query_duration_ms,
            "data_version": datetime.now(timezone.utc).strftime("%Y%m%d"),
            "visualization_type": "summary_dashboard",
        },
    )
