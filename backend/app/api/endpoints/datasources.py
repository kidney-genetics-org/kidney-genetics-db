"""
Data source API endpoints
"""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db, reject_nul_bytes, release_connection
from app.core.background_tasks import task_manager
from app.core.cache_service import get_cache_service
from app.core.constants import CACHE_TTL_LONG
from app.core.datasource_config import DATA_SOURCE_CONFIG, get_auto_update_sources
from app.core.dependencies import require_admin
from app.core.exceptions import DataSourceError, ResourceConflictError
from app.core.gene_filters import (
    count_filtered_genes_from_evidence_sql,
    get_gene_evidence_filter_join,
)
from app.core.logging import get_logger
from app.core.responses import ResponseBuilder
from app.models.gene import PipelineRun
from app.models.user import User
from app.schemas.datasource import DataSource, DataSourceStats

router = APIRouter(dependencies=[Depends(reject_nul_bytes)])
logger = get_logger(__name__)

AGGREGATES_CACHE_NAMESPACE = "datasources"


class _IncompleteAggregatesError(Exception):
    """The ClinGen counts failed. An exception, because the cache stores every returned value."""

    def __init__(self, aggregates: dict[str, Any]):
        super().__init__("ClinGen aggregates unavailable")
        self.aggregates = aggregates


def _evidence_version(db: Session) -> str:
    """Changes with every insert, update or delete in gene_evidence (each touches updated_at)."""
    row = db.execute(
        text(
            """
            SELECT COUNT(*), COALESCE(MAX(id), 0),
                   COALESCE(SUM(EXTRACT(EPOCH FROM updated_at)), 0)
            FROM gene_evidence
        """
        )
    ).one()
    release_connection(db)
    return ":".join(map(str, row))


def _query_evidence_aggregates(db: Session) -> dict[str, Any]:
    """Source-specific counts over all evidence JSONB (JSON-serializable, for the cache)."""
    # ClinGen: expert panels and classification levels
    try:
        clingen_metadata = db.execute(
            text(
                """
                WITH panels AS (
                    SELECT jsonb_array_elements_text(evidence_data->'expert_panels') as panel
                    FROM gene_evidence
                    WHERE source_name = 'ClinGen'
                ),
                validities AS (
                    SELECT jsonb_array_elements(evidence_data->'validities') as validity
                    FROM gene_evidence
                    WHERE source_name = 'ClinGen'
                )
                SELECT
                    (SELECT COUNT(DISTINCT panel) FROM panels) as panel_count,
                    (SELECT COUNT(DISTINCT validity->>'classification') FROM validities) as classification_count
            """
            )
        ).fetchone()
    except Exception:
        db.rollback()
        clingen_metadata = None

    # GenCC: submissions and submitters
    gencc_metadata = db.execute(
        text(
            """
            WITH submissions AS (
                SELECT jsonb_array_elements(evidence_data->'submissions') as submission
                FROM gene_evidence
                WHERE source_name = 'GenCC'
            )
            SELECT
                COUNT(*) as submission_count,
                COUNT(DISTINCT submission->>'submitter') as submitter_count
            FROM submissions
        """
        )
    ).fetchone()

    # HPO: phenotype terms (count distinct HPO IDs)
    hpo_metadata = db.execute(
        text(
            """
            WITH hpo_ids AS (
                -- Terms are {"id", "name"} objects; legacy rows hold bare ID strings (#421)
                SELECT DISTINCT COALESCE(term->>'id', term #>> '{}') as hpo_id
                FROM gene_evidence,
                    jsonb_array_elements(evidence_data->'hpo_terms') as term
                WHERE source_name = 'HPO'
            )
            SELECT COUNT(*) as phenotype_count
            FROM hpo_ids
        """
        )
    ).scalar()

    # PubTator: unique publications
    pubtator_metadata = db.execute(
        text(
            """
            SELECT COUNT(DISTINCT pmid) as unique_publications
            FROM (
                SELECT jsonb_array_elements_text(evidence_data->'pmids') as pmid
                FROM gene_evidence
                WHERE source_name = 'PubTator'
            ) pmids
        """
        )
    ).scalar()

    # Literature: unique curated publications
    literature_metadata = db.execute(
        text(
            """
            SELECT COUNT(DISTINCT pmid)
            FROM gene_evidence,
                 jsonb_array_elements_text(evidence_data->'publications') AS pmid
            WHERE source_name = 'Literature'
        """
        )
    ).scalar()

    # PanelApp: panels and regions
    panelapp_metadata = db.execute(
        text(
            """
            WITH panel_data AS (
                SELECT jsonb_array_elements(evidence_data->'panels') as panel
                FROM gene_evidence
                WHERE source_name = 'PanelApp'
            )
            SELECT
                COUNT(DISTINCT panel->>'name') as panel_count,
                COUNT(DISTINCT panel->>'region') as region_count
            FROM panel_data
        """
        )
    ).fetchone()

    # DiagnosticPanels: providers and panels
    diagnostic_metadata = db.execute(
        text(
            """
            WITH providers_panels AS (
                SELECT
                    jsonb_array_elements_text(evidence_data->'providers') as provider,
                    jsonb_array_elements_text(evidence_data->'panels') as panel
                FROM gene_evidence
                WHERE source_name = 'DiagnosticPanels'
            )
            SELECT
                COUNT(DISTINCT provider) as provider_count,
                COUNT(DISTINCT panel) as panel_count,
                ARRAY_AGG(DISTINCT provider ORDER BY provider) as providers
            FROM providers_panels
        """
        )
    ).fetchone()

    def as_list(row: Any) -> list[Any] | None:
        return list(row) if row else None

    return {
        "ClinGen": as_list(clingen_metadata),
        "GenCC": as_list(gencc_metadata),
        "HPO": hpo_metadata,
        "PubTator": pubtator_metadata,
        "Literature": literature_metadata,
        "PanelApp": as_list(panelapp_metadata),
        "DiagnosticPanels": as_list(diagnostic_metadata),
    }


async def _evidence_aggregates(db: Session) -> dict[str, Any]:
    """``_query_evidence_aggregates``, cached for as long as gene_evidence is unchanged."""

    def fetch() -> dict[str, Any]:
        aggregates = _query_evidence_aggregates(db)
        release_connection(db)
        if aggregates["ClinGen"] is None:
            raise _IncompleteAggregatesError(aggregates)
        return aggregates

    # Read the version first: evidence written in between only costs a recomputation
    version = await run_in_threadpool(_evidence_version, db)
    try:
        aggregates: dict[str, Any] = await get_cache_service(db).get_or_set(
            f"evidence_aggregates:{version}",
            lambda: run_in_threadpool(fetch),
            namespace=AGGREGATES_CACHE_NAMESPACE,
            ttl=CACHE_TTL_LONG,
        )
    except _IncompleteAggregatesError as e:
        return e.aggregates
    return aggregates


def _get_datasources_sync(db: Session, aggregates: dict[str, Any] | None = None) -> dict[str, Any]:
    """Synchronously gather datasource stats and metadata (runs in threadpool)."""
    sources = []

    try:
        # Get statistics for each source from the database (with score filtering)
        join_clause, filter_clause = get_gene_evidence_filter_join()
        result = db.execute(
            text(
                f"""
                SELECT
                    gene_evidence.source_name,
                    COUNT(DISTINCT gene_evidence.gene_id) as gene_count,
                    COUNT(*) as evidence_count,
                    MAX(gene_evidence.updated_at) as last_updated
                FROM gene_evidence
                {join_clause}
                WHERE {filter_clause}
                GROUP BY gene_evidence.source_name
                ORDER BY gene_evidence.source_name
            """
            )
        ).fetchall()

        # Fallback: if gene_scores view is stale (0 rows), query gene_evidence directly
        if not result:
            view_count = db.execute(text("SELECT COUNT(*) FROM gene_scores")).scalar()
            if view_count == 0:
                logger.sync_warning(
                    "gene_scores view has 0 rows — falling back to unfiltered query"
                )
            result = db.execute(
                text(
                    """
                    SELECT
                        source_name,
                        COUNT(DISTINCT gene_id) as gene_count,
                        COUNT(*) as evidence_count,
                        MAX(updated_at) as last_updated
                    FROM gene_evidence
                    GROUP BY source_name
                    ORDER BY source_name
                """
                )
            ).fetchall()
    except Exception:
        # Roll back aborted PostgreSQL transaction so subsequent queries succeed
        db.rollback()
        result = []

    # Create a mapping of source stats
    source_stats = {}
    for row in result:
        source_stats[row[0]] = {
            "gene_count": row[1],
            "evidence_count": row[2],
            "last_updated": row[3],
        }

    # Source-specific counts
    if aggregates is None:
        aggregates = _query_evidence_aggregates(db)
    clingen_metadata = aggregates["ClinGen"]
    gencc_metadata = aggregates["GenCC"]
    hpo_metadata = aggregates["HPO"]
    pubtator_metadata = aggregates["PubTator"]
    literature_metadata = aggregates["Literature"]
    panelapp_metadata = aggregates["PanelApp"]
    diagnostic_metadata = aggregates["DiagnosticPanels"]

    # No longer need to query static sources - they've been replaced by hybrid sources

    # Build data source list
    for source_name, config in DATA_SOURCE_CONFIG.items():
        if source_name in source_stats:
            # Source is active (has data)
            stats = DataSourceStats(
                gene_count=source_stats[source_name]["gene_count"],
                evidence_count=source_stats[source_name]["evidence_count"],
                last_updated=source_stats[source_name]["last_updated"],
                metadata={},
            )

            # Add source-specific meaningful metadata
            if source_name == "ClinGen" and clingen_metadata:
                stats.metadata["expert_panels"] = clingen_metadata[0] or 0
                stats.metadata["classifications"] = clingen_metadata[1] or 0
                stats.metadata["type"] = "Expert Curation"

            elif source_name == "GenCC" and gencc_metadata:
                stats.metadata["submissions"] = gencc_metadata[0] or 0
                stats.metadata["submitters"] = gencc_metadata[1] or 0
                stats.metadata["type"] = "Clinical Validity"

            elif source_name == "HPO":
                stats.metadata["phenotype_terms"] = hpo_metadata or 0
                stats.metadata["type"] = "Phenotype Ontology"

            elif source_name == "PubTator":
                stats.metadata["publications"] = pubtator_metadata or 0
                stats.metadata["type"] = "Literature Mining"
                stats.metadata["search_query"] = (
                    '("kidney disease" OR "renal disease") AND (gene OR syndrome) AND (variant OR mutation)'
                )

            elif source_name == "Literature":
                stats.metadata["publications"] = literature_metadata or 0
                stats.metadata["type"] = "Curated Literature"

            elif source_name == "PanelApp" and panelapp_metadata:
                stats.metadata["panels"] = panelapp_metadata[0] or 0
                stats.metadata["regions"] = panelapp_metadata[1] or 0
                stats.metadata["region_names"] = ["UK", "Australia"]
                stats.metadata["type"] = "Clinical Panels"

            elif source_name == "DiagnosticPanels" and diagnostic_metadata:
                stats.metadata["providers"] = diagnostic_metadata[0] or 0
                stats.metadata["panels"] = diagnostic_metadata[1] or 0
                stats.metadata["provider_list"] = [
                    p for p in (diagnostic_metadata[2] or []) if p and p != "test_provider"
                ]
                stats.metadata["type"] = "Diagnostic Labs"
                stats.metadata["upload_type"] = "manual"

            status = "active"
        else:
            # Source is configured but has no data
            if config.get("hybrid_source", False) or source_name == "DiagnosticPanels":
                # Manual upload source - show as ready
                status = "ready_for_upload"
                stats = DataSourceStats(
                    gene_count=0,
                    evidence_count=0,
                    last_updated=None,
                    metadata={
                        "upload_type": "manual",
                        "supported_formats": ["json", "csv", "tsv", "xlsx", "xls"],
                        "message": "Upload diagnostic panel files via the API",
                    },
                )
            else:
                status = "inactive"
                stats = None

        sources.append(
            DataSource(
                name=source_name,
                display_name=config["display_name"],
                description=config["description"],
                status=status,
                stats=stats,
                url=config["url"],
                documentation_url=config["documentation_url"],
            )
        )

    # Static sources have been replaced by hybrid source (DiagnosticPanels)

    # Get last pipeline run
    last_run = (
        db.query(PipelineRun)
        .filter(PipelineRun.status == "completed")
        .order_by(PipelineRun.completed_at.desc())
        .first()
    )

    # Count active sources
    active_count = len([s for s in sources if s.status == "active"])

    # Get actual unique gene count (only genes with evidence, respecting score filter)
    unique_genes = db.execute(text(count_filtered_genes_from_evidence_sql())).scalar() or 0

    # Fallback: count directly from gene_evidence when gene_scores view is stale (0 rows)
    if unique_genes == 0:
        view_row_count = db.execute(text("SELECT COUNT(*) FROM gene_scores")).scalar()
        if view_row_count == 0:
            logger.sync_warning(
                "gene_scores view has 0 rows — falling back to unfiltered gene count"
            )
        unique_genes = (
            db.execute(text("SELECT COUNT(DISTINCT gene_id) FROM gene_evidence")).scalar() or 0
        )

    # Get orphaned gene count
    orphaned_genes = (
        db.execute(
            text("""
        SELECT COUNT(*)
        FROM genes g
        WHERE NOT EXISTS (
            SELECT 1 FROM gene_evidence ge WHERE ge.gene_id = g.id
        )
    """)
        ).scalar()
        or 0
    )

    # Get total evidence records
    total_evidence = db.execute(text("SELECT COUNT(*) FROM gene_evidence")).scalar() or 0

    # Get last update from any source
    last_update = db.execute(text("SELECT MAX(updated_at) FROM gene_evidence")).scalar()

    # Source coverage: share of the same filtered genes that have evidence from >= 2 sources
    join_clause, filter_clause = get_gene_evidence_filter_join()
    multi_source_genes = (
        db.execute(
            text(
                f"""
                SELECT COUNT(*) FROM (
                    SELECT gene_evidence.gene_id
                    FROM gene_evidence
                    {join_clause}
                    WHERE {filter_clause}
                    GROUP BY gene_evidence.gene_id
                    HAVING COUNT(DISTINCT gene_evidence.source_name) >= 2
                ) multi
            """
            )
        ).scalar()
        or 0
    )
    source_coverage = round(multi_source_genes * 100 / unique_genes) if unique_genes else 0

    # Field explanations for tooltips
    explanations = {
        "active_sources": "Number of data sources currently integrated and providing gene evidence",
        "unique_genes": f"Total number of distinct genes across all sources ({unique_genes:,} genes with kidney disease associations)",
        "source_coverage": f"{source_coverage}% of genes with evidence ({multi_source_genes:,} of {unique_genes:,}) are supported by two or more independent sources.",
        "last_updated": "Most recent data update from any source. Updates occur when sources are refreshed or new data is uploaded.",
        # Source-specific explanations
        "expert_panels": "Number of clinical expert panels that have reviewed and validated gene-disease relationships",
        "classifications": "Different levels of gene-disease validity (Definitive, Strong, Moderate, Limited, Disputed, Refuted)",
        "submissions": "Individual gene-disease relationship submissions from consortium members",
        "submitters": "Number of organizations contributing gene-disease validity assessments",
        "phenotypes": "Distinct Human Phenotype Ontology terms associated with kidney/urinary system abnormalities",
        "publications": "Unique PubMed articles linked to kidney disease genes in this source",
        "panels": "Clinical or diagnostic gene panels for kidney disease testing",
        "regions": "Geographic regions or organizations maintaining the gene panels",
        "providers": "Commercial diagnostic laboratories offering kidney genetic testing panels",
    }

    return ResponseBuilder.build_success_response(
        data={
            "sources": sources,
            "total_active": active_count,
            "total_sources": len(sources),
            "last_pipeline_run": last_run.completed_at if last_run else None,
            "total_unique_genes": unique_genes,
            "multi_source_genes": multi_source_genes,
            "source_coverage": source_coverage,
            "orphaned_genes": orphaned_genes,
            "total_evidence_records": total_evidence,
            "last_data_update": last_update,
            "explanations": explanations,
        }
    )


@router.get("/")
async def get_datasources(db: Session = Depends(get_db)) -> dict[str, Any]:
    """
    Get information about all data sources and their current status
    """
    aggregates = await _evidence_aggregates(db)
    return await run_in_threadpool(_get_datasources_sync, db, aggregates)


@router.get("/DiagnosticPanels/providers")
async def get_diagnostic_panel_providers(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Scraper provenance (URLs, scrape date, panels) for each diagnostic panel provider."""
    from app.services.hybrid_source_manager import list_diagnostic_panel_providers

    providers = await run_in_threadpool(list_diagnostic_panel_providers, db)
    return ResponseBuilder.build_success_response(data=providers, meta={"count": len(providers)})


def _get_datasource_sync(source_name: str, db: Session) -> dict[str, Any]:
    """Synchronously fetch detailed datasource stats and top genes."""
    config = DATA_SOURCE_CONFIG[source_name]

    # Get statistics
    stats = db.execute(
        text(
            """
            SELECT
                COUNT(DISTINCT gene_id) as gene_count,
                COUNT(*) as evidence_count,
                MAX(updated_at) as last_updated
            FROM gene_evidence
            WHERE source_name = :source_name
        """
        ),
        {"source_name": source_name},
    ).fetchone()

    if stats and stats[0] > 0:
        # Get top genes for this source by their score in the gene_scores materialized view (a
        # live rescoring ranks all evidence); genes not refreshed into it yet are not listed
        top_genes = db.execute(
            text(
                """
                SELECT
                    g.approved_symbol,
                    (gs.source_scores ->> ge.source_name)::float AS normalized_score,
                    CASE
                        WHEN ge.source_name = 'PanelApp' THEN
                            jsonb_array_length(COALESCE(ge.evidence_data->'panels', '[]'::jsonb))
                        WHEN ge.source_name = 'PubTator' THEN
                            COALESCE((ge.evidence_data->>'publication_count')::int, 0)
                        WHEN ge.source_name LIKE 'static_%' THEN
                            jsonb_array_length(COALESCE(ge.evidence_data->'panels', '[]'::jsonb))
                        ELSE 0
                    END as count
                FROM gene_evidence ge
                JOIN genes g ON ge.gene_id = g.id
                JOIN gene_scores gs ON gs.gene_id = ge.gene_id
                WHERE ge.source_name = :source_name
                  AND gs.source_scores ->> ge.source_name IS NOT NULL
                ORDER BY normalized_score DESC, g.approved_symbol
                LIMIT 10
            """
            ),
            {"source_name": source_name},
        ).fetchall()

        return ResponseBuilder.build_success_response(
            data={
                "name": source_name,
                "display_name": config["display_name"],
                "description": config["description"],
                "status": "active",
                "url": config["url"],
                "documentation_url": config["documentation_url"],
                "stats": {
                    "gene_count": stats[0],
                    "evidence_count": stats[1],
                    "last_updated": stats[2].isoformat() if stats[2] else None,
                },
                "top_genes": [
                    {
                        "symbol": gene[0],
                        "score": round(gene[1], 4) if gene[1] is not None else 0.0,
                        "count": gene[2],
                    }
                    for gene in top_genes
                ],
            }
        )
    else:
        return ResponseBuilder.build_success_response(
            data={
                "name": source_name,
                "display_name": config["display_name"],
                "description": config["description"],
                "status": "inactive" if source_name not in ["HPO"] else "error",
                "url": config["url"],
                "documentation_url": config["documentation_url"],
                "stats": None,
                "message": "No data available for this source",
            }
        )


@router.get("/{source_name}")
async def get_datasource(source_name: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """
    Get detailed information about a specific data source
    """
    if source_name not in DATA_SOURCE_CONFIG:
        raise HTTPException(status_code=404, detail=f"Unknown data source '{source_name}'")
    return await run_in_threadpool(_get_datasource_sync, source_name, db)


@router.post("/{source_name}/update")
async def update_datasource(
    source_name: str,
    mode: Literal["smart", "full"] = Query(
        "smart", description="Update mode: smart (incremental) or full (complete refresh)"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Trigger update for a specific data source with mode selection.

    Modes:
    - smart: Incremental update, stops when hitting database duplicates (default)
    - full: Complete refresh, deletes existing entries first
    """
    if source_name not in DATA_SOURCE_CONFIG:
        raise HTTPException(status_code=404, detail=f"Unknown data source '{source_name}'")

    try:
        await task_manager.run_source(source_name, mode=mode)
        return ResponseBuilder.build_success_response(
            data={
                "message": f"{mode.capitalize()} update triggered for {source_name}",
                "status": "started",
                "mode": mode,
            }
        )
    except ResourceConflictError:
        raise  # 409: nothing was triggered
    except Exception as e:
        raise DataSourceError(source_name, "update", f"Failed to start update: {e!s}") from e


@router.post("/update-all")
async def update_all_datasources(
    db: Session = Depends(get_db), current_user: User = Depends(require_admin)
) -> dict[str, Any]:
    """
    Trigger updates for all available data sources that support auto-update
    """
    try:
        sources = get_auto_update_sources()
        started, already_running = [], []
        for source_name in sources:
            try:
                await task_manager.run_source(source_name)
                started.append(source_name)
            except ResourceConflictError:
                already_running.append(source_name)

        return ResponseBuilder.build_success_response(
            data={
                "message": f"Updates triggered for {len(started)} sources",
                "sources": started,
                "already_running": already_running,
                "status": "started",
            }
        )
    except Exception as e:
        raise DataSourceError("multiple", "bulk_update", f"Failed to start updates: {e!s}") from e
