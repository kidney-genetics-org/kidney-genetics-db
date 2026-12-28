"""
Gene API endpoints - JSON:API compliant using reusable components
"""

import csv
import hashlib
import io
import json
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db, release_connection
from app.core.cache_service import get_cache_service
from app.core.datasource_config import API_DEFAULTS_CONFIG
from app.core.dependencies import require_curator
from app.core.exceptions import GeneNotFoundError, ValidationError
from app.core.jsonapi import (
    build_jsonapi_response,
    get_jsonapi_params,
    get_range_filters,
    get_search_filter,
    get_sort_param,
    jsonapi_endpoint,
)
from app.core.logging import get_logger
from app.core.rate_limit import LIMIT_GENE_LIST, LIMIT_NETWORK, limiter
from app.models.gene import Gene, GeneEvidence
from app.models.user import User
from app.schemas.gene import GeneCreate
from app.schemas.network import (
    HPOClassificationData,
    HPOClassificationRequest,
    HPOClassificationResponse,
)

router = APIRouter()
logger = get_logger(__name__)

# Cache constants for CacheService integration
METADATA_CACHE_KEY = "filter_metadata"
METADATA_CACHE_NAMESPACE = "genes_metadata"
METADATA_CACHE_TTL = 300  # 5 minutes

HPO_CACHE_NAMESPACE = "hpo_classifications"
HPO_CACHE_TTL = 3600  # 1 hour

# #447: a secondary neoplasia share this large still flags renal-tumour risk (PALB2: 0.33)
RENAL_NEOPLASIA_MIN_SCORE = 0.25
# Badge only; ClinGen/GenCC assertions of these genes still count toward the score (#447).
RENAL_NEOPLASIA_SQL = f"""EXISTS (
    SELECT 1 FROM gene_annotations ga_rn
    WHERE ga_rn.gene_id = g.id AND ga_rn.source = 'hpo'
      AND (ga_rn.annotations->'classification'->'clinical_group'->>'primary' = 'neoplasia'
           OR (ga_rn.annotations->'classification'->'clinical_group'->'scores'->>'neoplasia')
              ::float >= {RENAL_NEOPLASIA_MIN_SCORE})
)"""

# Note: Gene annotations endpoints are in annotation_retrieval, annotation_updates,
# and percentile_management modules


async def get_filter_metadata(db: Session) -> dict[str, Any]:
    """Get filter metadata with CacheService caching."""

    def _fetch_metadata() -> dict[str, Any]:
        max_count_result = db.execute(text("SELECT MAX(evidence_count) FROM gene_scores")).scalar()
        sources_result = db.execute(
            text("SELECT DISTINCT source_name FROM gene_evidence ORDER BY source_name")
        ).fetchall()

        tier_distribution_query = text("""
            SELECT evidence_group, evidence_tier, COUNT(*) as gene_count
            FROM gene_scores WHERE percentage_score > 0
            GROUP BY evidence_group, evidence_tier
            ORDER BY
                CASE evidence_group
                    WHEN 'well_supported' THEN 1
                    WHEN 'emerging_evidence' THEN 2
                    ELSE 3
                END,
                MIN(percentage_score) DESC
        """)
        tier_results = db.execute(tier_distribution_query).fetchall()
        release_connection(db)

        tier_meta: dict[str, dict[str, int]] = {"well_supported": {}, "emerging_evidence": {}}
        for row in tier_results:
            group = row.evidence_group
            tier = row.evidence_tier
            count = row.gene_count
            if group in tier_meta:
                tier_meta[group][tier] = count

        tier_meta["well_supported"]["total"] = sum(tier_meta["well_supported"].values())
        tier_meta["emerging_evidence"]["total"] = sum(tier_meta["emerging_evidence"].values())

        return {
            "max_count": max_count_result or 0,
            "sources": [row[0] for row in sources_result],
            "tier_distribution": tier_meta,
        }

    metadata: dict[str, Any] = await get_cache_service(db).get_or_set(
        METADATA_CACHE_KEY,
        lambda: run_in_threadpool(_fetch_metadata),
        namespace=METADATA_CACHE_NAMESPACE,
        ttl=METADATA_CACHE_TTL,
    )
    return metadata


def invalidate_metadata_cache_sync(db: Session) -> None:
    """Drop cached filter metadata, also from the database for the other processes."""
    cache = get_cache_service(db)
    cache.clear_namespace_sync(METADATA_CACHE_NAMESPACE)
    logger.sync_info("Metadata cache invalidated")


def log_slow_query(
    query_name: str,
    execution_time_ms: float,
    threshold_ms: float = 50,
    query_preview: str | None = None,
) -> None:
    """
    Log queries that exceed performance threshold.

    Queries >50ms should be monitored. Queries >100ms should be
    considered for thread pool offloading to prevent event loop blocking.

    Args:
        query_name: Descriptive name of the query
        execution_time_ms: Query execution time in milliseconds
        threshold_ms: Threshold above which to log (default: 50ms)
        query_preview: Optional query preview (first 200 chars)
    """
    if execution_time_ms > threshold_ms:
        # Suggest thread pool offloading for very slow queries
        if execution_time_ms > 100:
            logger.sync_warning(
                f"CONSIDER OFFLOADING: {query_name}",
                execution_time_ms=round(execution_time_ms, 2),
                threshold_ms=threshold_ms,
                recommendation="Use loop.run_in_executor() or run_in_threadpool() for queries >100ms",
                query_preview=query_preview[:200] if query_preview else None,
            )
        else:
            logger.sync_warning(
                f"Slow query detected: {query_name}",
                execution_time_ms=round(execution_time_ms, 2),
                threshold_ms=threshold_ms,
                query_preview=query_preview[:200] if query_preview else None,
            )


def transform_gene_to_jsonapi(results: Any) -> list[dict[str, Any]]:
    """Transform gene query results to JSON:API format."""
    data = []
    for row in results:
        data.append(
            {
                "type": "genes",
                "id": str(row[0]),
                "attributes": {
                    "hgnc_id": row[1],
                    "approved_symbol": row[2],
                    "aliases": row[3] or [],
                    "created_at": row[4].isoformat() if row[4] else None,
                    "updated_at": row[5].isoformat() if row[5] else None,
                    "evidence_count": row[6],
                    "evidence_score": float(row[7]) if row[7] is not None else None,
                    "evidence_tier": row[8],
                    "evidence_group": row[9],
                    # Skip row[10] (tier_sort_order) and row[11] (group_sort_order) - internal use only
                    "sources": list(row[12]) if row[12] else [],
                    "renal_neoplasia": row[13],
                },
            }
        )
    return data


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe_cell(value: Any) -> Any:
    """Guard string cells against spreadsheet formula injection (OWASP CSV injection)."""
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def _build_gene_list_clauses(
    *,
    search: str | None,
    score_range: tuple[float | None, float | None],
    count_range: tuple[int | None, int | None],
    filter_source: str | None,
    hide_zero_scores: bool,
    filter_tier: str | None,
    filter_group: str | None,
    filter_renal_neoplasia: bool | None,
    filter_ids: str | None,
    sort: str | None,
) -> tuple[str, str, dict[str, Any], str]:
    """Build parameterized WHERE and ORDER BY clauses shared by list and export endpoints."""
    base_where_clauses: list[str] = ["1=1"]
    query_params: dict[str, Any] = {}

    if search:
        base_where_clauses.append(
            "(g.approved_symbol ILIKE :search ESCAPE '\\' OR g.hgnc_id ILIKE :search ESCAPE '\\')"
        )
        escaped = search.replace("\\", r"\\").replace("%", r"\%").replace("_", r"\_")
        query_params["search"] = f"%{escaped}%"

    min_score, max_score = score_range
    if min_score is not None:
        base_where_clauses.append("gs.percentage_score >= :min_score")
        query_params["min_score"] = min_score

    if max_score is not None:
        base_where_clauses.append("gs.percentage_score <= :max_score")
        query_params["max_score"] = max_score

    min_count, max_count = count_range
    if min_count is not None:
        base_where_clauses.append("gs.evidence_count >= :min_count")
        query_params["min_count"] = min_count

    if max_count is not None:
        base_where_clauses.append("gs.evidence_count <= :max_count")
        query_params["max_count"] = max_count

    if filter_source:
        base_where_clauses.append(
            "EXISTS (SELECT 1 FROM gene_evidence ge2 WHERE ge2.gene_id = g.id AND ge2.source_name = :source)"
        )
        query_params["source"] = filter_source

    if filter_tier:
        valid_tiers = [
            "comprehensive_support",
            "multi_source_support",
            "established_support",
            "preliminary_evidence",
            "minimal_evidence",
        ]
        requested_tiers = [t.strip() for t in filter_tier.split(",") if t.strip()]
        invalid_tiers = [t for t in requested_tiers if t not in valid_tiers]
        if invalid_tiers:
            raise ValidationError(
                field="filter[tier]",
                reason=f"Invalid tier(s): {', '.join(invalid_tiers)}. Must be one of: {', '.join(valid_tiers)}",
            )
        if requested_tiers:
            base_where_clauses.append("gs.evidence_tier = ANY(:filter_tiers)")
            query_params["filter_tiers"] = requested_tiers

    if filter_group:
        valid_groups = ["well_supported", "emerging_evidence"]
        if filter_group not in valid_groups:
            raise ValidationError(
                field="filter[group]",
                reason=f"Invalid group. Must be one of: {', '.join(valid_groups)}",
            )
        base_where_clauses.append("gs.evidence_group = :group")
        query_params["group"] = filter_group

    if filter_renal_neoplasia is not None:
        base_where_clauses.append(
            RENAL_NEOPLASIA_SQL if filter_renal_neoplasia else f"NOT {RENAL_NEOPLASIA_SQL}"
        )

    if filter_ids:
        requested_ids = []
        for id_str in filter_ids.split(","):
            id_str = id_str.strip()
            if id_str.isdecimal():  # isdigit() also accepts "²", which int() rejects
                requested_ids.append(int(id_str))

        if not requested_ids:
            raise ValidationError(field="filter[ids]", reason="No valid gene IDs provided")

        max_gene_ids = API_DEFAULTS_CONFIG.get("max_gene_ids", 5000)
        if len(requested_ids) > max_gene_ids:
            raise ValidationError(
                field="filter[ids]", reason=f"Maximum {max_gene_ids} gene IDs allowed per request"
            )

        base_where_clauses.append("g.id = ANY(:gene_ids)")
        query_params["gene_ids"] = requested_ids

        logger.sync_debug(
            "Filtering by gene IDs", count=len(requested_ids), first_five=requested_ids[:5]
        )

    base_where_clause = " AND ".join(base_where_clauses)
    where_clauses = (
        [*base_where_clauses, "gs.percentage_score > 0"] if hide_zero_scores else base_where_clauses
    )
    where_clause = " AND ".join(where_clauses)

    sort_fields: list[str] = []
    if sort:
        field_mapping = {
            "id": "g.id",
            "symbol": "g.approved_symbol",
            "approved_symbol": "g.approved_symbol",
            "hgnc_id": "g.hgnc_id",
            "score": "evidence_score",
            "evidence_score": "evidence_score",
            "count": "evidence_count",
            "evidence_count": "evidence_count",
            "created_at": "g.created_at",
            "updated_at": "g.updated_at",
            "evidence_tier": "tier_sort_order",
            "evidence_group": "group_sort_order",
        }
        for field in sort.split(","):
            field = field.strip()
            if field:
                if field.startswith("-"):
                    column = field[1:]
                    direction = "DESC NULLS LAST"
                else:
                    column = field.lstrip("+")
                    direction = "ASC NULLS FIRST"
                if column in field_mapping:
                    sort_fields.append(f"{field_mapping[column]} {direction}")
    else:
        sort_fields = ["evidence_score DESC NULLS LAST", "g.approved_symbol ASC"]
    # Unique final key: without it, LIMIT/OFFSET over ties repeats or skips genes.
    sort_clause = f" ORDER BY {', '.join([*sort_fields, 'g.id ASC'])}"

    return base_where_clause, where_clause, query_params, sort_clause


def _gene_select_sql(where_clause: str, sort_clause: str, *, paginated: bool) -> str:
    limit_sql = "LIMIT :limit OFFSET :offset" if paginated else ""
    return f"""
        WITH evidence_agg AS (
            SELECT gene_id,
                   COUNT(*) as evidence_count,
                   array_agg(DISTINCT source_name ORDER BY source_name) as sources
            FROM gene_evidence
            GROUP BY gene_id
        ), page AS MATERIALIZED (
        SELECT
            g.id,
            g.hgnc_id,
            g.approved_symbol,
            g.aliases,
            g.created_at,
            g.updated_at,
            COALESCE(ea.evidence_count, 0) as evidence_count,
            gs.percentage_score as evidence_score,
            gs.evidence_tier,
            gs.evidence_group,
            CASE gs.evidence_tier
                WHEN 'comprehensive_support' THEN 1
                WHEN 'multi_source_support' THEN 2
                WHEN 'established_support' THEN 3
                WHEN 'preliminary_evidence' THEN 4
                WHEN 'minimal_evidence' THEN 5
                ELSE 999
            END as tier_sort_order,
            CASE gs.evidence_group
                WHEN 'well_supported' THEN 1
                WHEN 'emerging_evidence' THEN 2
                ELSE 999
            END as group_sort_order,
            COALESCE(ea.sources, ARRAY[]::text[]) as sources
        FROM genes g
        LEFT JOIN gene_scores gs ON gs.gene_id = g.id
        LEFT JOIN evidence_agg ea ON ea.gene_id = g.id
        WHERE {where_clause}
        {sort_clause}
        {limit_sql}
        )
        SELECT g.*, {RENAL_NEOPLASIA_SQL} as renal_neoplasia
        FROM page g
        {sort_clause}
    """


@router.get("/", response_model=dict)
@limiter.limit(LIMIT_GENE_LIST)
@jsonapi_endpoint(
    resource_type="genes", model=Gene, searchable_fields=["approved_symbol", "hgnc_id"]
)
async def get_genes(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    # JSON:API pagination
    params: dict = Depends(get_jsonapi_params),
    # JSON:API filters
    search: str | None = Depends(get_search_filter),
    score_range: tuple[float | None, float | None] = Depends(
        get_range_filters("score", min_ge=0, max_le=100)
    ),
    count_range: tuple[int | None, int | None] = Depends(get_range_filters("count", min_ge=0)),
    filter_source: str | None = Query(None, alias="filter[source]"),
    hide_zero_scores: bool = Query(
        default=API_DEFAULTS_CONFIG.get("hide_zero_scores", True),
        alias="filter[hide_zero_scores]",
        description="Hide genes with evidence_score=0 (default: true)",
    ),
    filter_tier: str | None = Query(
        None,
        alias="filter[tier]",
        description="Filter by evidence tier (comprehensive_support, multi_source_support, established_support, preliminary_evidence, minimal_evidence)",
    ),
    filter_group: str | None = Query(
        None,
        alias="filter[group]",
        description="Filter by evidence group (well_supported, emerging_evidence)",
    ),
    filter_renal_neoplasia: bool | None = Query(
        None,
        alias="filter[renal_neoplasia]",
        description="true: only renal-neoplasia genes (HPO); false: exclude them (#447)",
    ),
    # NEW: Filter by gene IDs (for URL state restoration)
    filter_ids: str | None = Query(
        None,
        alias="filter[ids]",
        description=f"Filter by gene IDs (comma-separated, max {API_DEFAULTS_CONFIG.get('max_gene_ids', 5000)}). Used for URL state restoration.",
    ),
    # JSON:API sorting
    sort: str | None = Depends(get_sort_param("-evidence_score,approved_symbol")),
) -> dict[str, Any]:
    """
    Get genes with JSON:API compliant response using reusable components.

    Query parameters follow JSON:API specification:
    - Pagination: page[number], page[size]
    - Filtering: filter[search], filter[min_score], filter[source], filter[ids], etc.
    - Sorting: sort=-evidence_score,approved_symbol (prefix with - for descending)

    NEW: filter[ids] - Filter by comma-separated gene IDs for URL state restoration.
              Used when users share network analysis URLs with specific gene sets.
              Example: /api/genes?filter[ids]=1,2,3,4,5&page[size]=100

    meta.genes_without_evidence counts all genes that have no evidence rows. It is not the
    full set of zero-score genes: a gene whose only evidence is a ClinGen/GenCC "No Known
    Disease Relationship" or an unknown GenCC classification also scores 0.
    """
    # IMPORTANT: Do NOT cache filter[ids] queries because:
    # 1. They are paginated requests (page 1, 2, 3, etc.)
    # 2. Cache key doesn't include page number, causing all pages to return same cached result
    # 3. This is only used for URL restoration (one-time operation), so caching provides no benefit
    # 4. Caching was causing bug: 614 IDs requested but 700 genes returned (page 1 cached, returned 7 times)
    #
    # If caching is needed in future, cache key MUST include page number:
    # cache_key = f"genes_ids_{filter_ids}_page{page_number}"

    base_where_clause, where_clause, query_params, sort_clause = _build_gene_list_clauses(
        search=search,
        score_range=score_range,
        count_range=count_range,
        filter_source=filter_source,
        hide_zero_scores=hide_zero_scores,
        filter_tier=filter_tier,
        filter_group=filter_group,
        filter_renal_neoplasia=filter_renal_neoplasia,
        filter_ids=filter_ids,
        sort=sort,
    )

    # Compute filtered total and zero-score count in one query under active filters
    count_query = f"""
        SELECT
            COUNT(DISTINCT g.id) AS total_unfiltered,
            COUNT(DISTINCT g.id) FILTER (WHERE gs.percentage_score > 0) AS total_nonzero
        FROM genes g
        LEFT JOIN gene_scores gs ON gs.gene_id = g.id
        WHERE {base_where_clause}
    """

    # Data query - sources and evidence_count fetched via CTE for efficiency
    data_query = _gene_select_sql(where_clause, sort_clause, paginated=True)

    # Apply pagination
    page_number = params["page_number"]
    page_size = params["page_size"]
    offset = (page_number - 1) * page_size

    data_params = {**query_params, "limit": page_size, "offset": offset}

    def _run_list_queries() -> tuple[int, int, list[Any], int]:
        t0 = time.time()
        count_row = db.execute(text(count_query), query_params).one()
        log_slow_query("count_query", (time.time() - t0) * 1000, query_preview=count_query)
        total_unfiltered = int(count_row.total_unfiltered or 0)
        total_nonzero = int(count_row.total_nonzero or 0)

        t1 = time.time()
        rows = db.execute(text(data_query), data_params).fetchall()
        log_slow_query("data_query", (time.time() - t1) * 1000, query_preview=data_query)

        # Genes with no evidence rows at all (independent of filters); see docstring (#337)
        no_evidence = db.execute(
            text(
                "SELECT COUNT(*) FROM genes g WHERE NOT EXISTS "
                "(SELECT 1 FROM gene_evidence ge WHERE ge.gene_id = g.id)"
            )
        ).scalar_one()
        release_connection(db)
        return total_unfiltered, total_nonzero, rows, int(no_evidence)

    total_unfiltered, total_nonzero, results, genes_without_evidence = await run_in_threadpool(
        _run_list_queries
    )
    total = total_nonzero if hide_zero_scores else total_unfiltered

    # Transform to JSON:API format
    data = transform_gene_to_jsonapi(results)

    # Get cached filter metadata (replaces 3 queries with single cached call)
    cached_metadata = await get_filter_metadata(db)

    filter_meta = {
        "evidence_score": {"min": 0, "max": 100},
        "evidence_count": {"min": 0, "max": cached_metadata["max_count"]},
        "available_sources": cached_metadata["sources"],
    }

    # Build response using reusable helper
    response = build_jsonapi_response(
        data=data,
        total=total,
        page_number=page_number,
        page_size=page_size,
        base_url="/api/genes",
    )

    # Add filter metadata to response
    response["meta"]["filters"] = filter_meta
    response["meta"]["evidence_tiers"] = cached_metadata["tier_distribution"]
    response["meta"]["valid_tiers"] = [
        "comprehensive_support",
        "multi_source_support",
        "established_support",
        "preliminary_evidence",
        "minimal_evidence",
    ]
    response["meta"]["valid_groups"] = ["well_supported", "emerging_evidence"]

    # Add zero-score filtering metadata (scoped to active filters)
    if hide_zero_scores:
        response["meta"]["total_genes"] = total_unfiltered
        response["meta"]["hidden_zero_scores"] = total_unfiltered - total_nonzero
    else:
        response["meta"]["total_genes"] = total_unfiltered
        response["meta"]["hidden_zero_scores"] = 0

    response["meta"]["genes_without_evidence"] = genes_without_evidence

    # NOTE: We do NOT cache filter[ids] queries (see comment above for explanation)
    # This prevents the pagination bug where all pages return the same cached result

    return response


@router.get("/export")
@limiter.limit(LIMIT_GENE_LIST)
async def export_genes(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    format: Literal["csv", "json"] = Query("csv", description="Export format: csv or json"),
    search: str | None = Depends(get_search_filter),
    score_range: tuple[float | None, float | None] = Depends(
        get_range_filters("score", min_ge=0, max_le=100)
    ),
    count_range: tuple[int | None, int | None] = Depends(get_range_filters("count", min_ge=0)),
    filter_source: str | None = Query(None, alias="filter[source]"),
    hide_zero_scores: bool = Query(
        default=API_DEFAULTS_CONFIG.get("hide_zero_scores", True),
        alias="filter[hide_zero_scores]",
    ),
    filter_tier: str | None = Query(None, alias="filter[tier]"),
    filter_group: str | None = Query(None, alias="filter[group]"),
    filter_renal_neoplasia: bool | None = Query(None, alias="filter[renal_neoplasia]"),
    filter_ids: str | None = Query(None, alias="filter[ids]"),
    sort: str | None = Depends(get_sort_param("-evidence_score,approved_symbol")),
) -> Response:
    """Export all genes matching the active filters as CSV or JSON in a single request (#559)."""
    _, where_clause, query_params, sort_clause = _build_gene_list_clauses(
        search=search,
        score_range=score_range,
        count_range=count_range,
        filter_source=filter_source,
        hide_zero_scores=hide_zero_scores,
        filter_tier=filter_tier,
        filter_group=filter_group,
        filter_renal_neoplasia=filter_renal_neoplasia,
        filter_ids=filter_ids,
        sort=sort,
    )
    data_query = _gene_select_sql(where_clause, sort_clause, paginated=False)

    def _run_export() -> list[Any]:
        rows = db.execute(text(data_query), query_params).fetchall()
        release_connection(db)
        return list(rows)

    rows = await run_in_threadpool(_run_export)
    records = [
        {
            "id": row[0],
            "hgnc_id": row[1],
            "approved_symbol": row[2],
            "aliases": list(row[3]) if row[3] else [],
            "evidence_count": row[6],
            "evidence_score": float(row[7]) if row[7] is not None else None,
            "evidence_tier": row[8],
            "evidence_group": row[9],
            "sources": list(row[12]) if row[12] else [],
            "renal_neoplasia": bool(row[13]),
        }
        for row in rows
    ]

    if format == "json":
        return Response(
            content=json.dumps(records, indent=2),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="kidney-genetics-genes.json"'},
        )

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(
        [
            "approved_symbol",
            "hgnc_id",
            "aliases",
            "evidence_score",
            "evidence_tier",
            "evidence_group",
            "evidence_count",
            "sources",
            "renal_neoplasia",
        ]
    )
    for rec in records:
        writer.writerow(
            [
                _csv_safe_cell(rec["approved_symbol"]),
                _csv_safe_cell(rec["hgnc_id"]),
                _csv_safe_cell(";".join(rec["aliases"])),
                "" if rec["evidence_score"] is None else rec["evidence_score"],
                _csv_safe_cell(rec["evidence_tier"]),
                _csv_safe_cell(rec["evidence_group"]),
                rec["evidence_count"],
                _csv_safe_cell(";".join(rec["sources"])),
                rec["renal_neoplasia"],
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="kidney-genetics-genes.csv"'},
    )


@router.get("/resolve", response_model=dict)
async def resolve_gene(
    query: str = Query(..., description="Free-text gene identifier to resolve"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Resolve a free-text gene identifier to its canonical gene identity.

    PUBLIC endpoint (no authentication). Declared BEFORE ``/{gene_symbol}`` so
    it is not shadowed by the path parameter.

    Branches by identifier shape (HGNC id, Ensembl gene id, NCBI/Entrez id,
    UniProt accession, exact symbol, then alias / previous-symbol / name).

    Returns (JSON:API-shaped):
        - single match -> 200 ``{data: {type, id, attributes:{hgnc_id,
          approved_symbol, matched_on, match_type}}, meta:{...}}``
        - ambiguous (multiple distinct candidates) -> 200 ``{data: null,
          meta: {ambiguous: true, candidates: [{id, hgnc_id,
          approved_symbol}, ...]}}``
        - no match -> 404 (GeneNotFoundError)
    """
    from app.crud.gene import (
        _DIGITS_RE,
        _ENSG_RE,
        _HGNC_RE,
        _UNIPROT_RE,
        MATCH_ALIAS,
        MATCH_ENSEMBL,
        MATCH_HGNC,
        MATCH_NCBI,
        MATCH_SYMBOL,
        MATCH_UNIPROT,
        gene_crud,
    )

    # Offload the (potentially JSONB-heavy) resolution to a thread pool so the
    # event loop is never blocked (non-blocking pattern).
    result = await run_in_threadpool(lambda: gene_crud.resolve_query(db, query))

    if result is None:
        raise GeneNotFoundError(query)

    # Ambiguous: multiple distinct candidate genes.
    if isinstance(result, list):
        return {
            "data": None,
            "meta": {
                "ambiguous": True,
                "query": query,
                "candidates": [
                    {
                        "id": str(candidate.id),
                        "hgnc_id": candidate.hgnc_id,
                        "approved_symbol": candidate.approved_symbol,
                    }
                    for candidate in result
                ],
            },
        }

    # Single match: classify the branch that matched for `match_type`.
    q = query.strip()
    if _HGNC_RE.match(q):
        match_type = MATCH_HGNC
    elif _ENSG_RE.match(q):
        match_type = MATCH_ENSEMBL
    elif _DIGITS_RE.match(q):
        match_type = MATCH_NCBI
    elif _UNIPROT_RE.match(q) and q.upper() != (result.approved_symbol or "").upper():
        match_type = MATCH_UNIPROT
    elif q.upper() == (result.approved_symbol or "").upper():
        match_type = MATCH_SYMBOL
    else:
        match_type = MATCH_ALIAS

    return {
        "data": {
            "type": "gene",
            "id": str(result.id),
            "attributes": {
                "hgnc_id": result.hgnc_id,
                "approved_symbol": result.approved_symbol,
                "matched_on": query,
                "match_type": match_type,
            },
        },
        "meta": {
            "ambiguous": False,
            "query": query,
        },
    }


@router.get("/{gene_symbol}", response_model=dict)
@jsonapi_endpoint(resource_type="genes", model=Gene)
async def get_gene(
    gene_symbol: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Get single gene by symbol with JSON:API format.
    """

    def _fetch_gene_detail() -> dict[str, Any]:
        gene = (
            db.query(Gene).filter(func.upper(Gene.approved_symbol) == gene_symbol.upper()).first()
        )
        if not gene:
            raise GeneNotFoundError(gene_symbol)

        score_result = db.execute(
            text("""
                SELECT
                    evidence_count,
                    percentage_score,
                    source_scores,
                    evidence_tier,
                    evidence_group
                FROM gene_scores
                WHERE gene_id = :gene_id
            """),
            {"gene_id": gene.id},
        ).first()

        sources_result = db.execute(
            text("""
                SELECT DISTINCT source_name
                FROM gene_evidence
                WHERE gene_id = :gene_id
                ORDER BY source_name
            """),
            {"gene_id": gene.id},
        ).fetchall()

        sources = [row[0] for row in sources_result]

        renal_neoplasia = db.execute(
            text(f"SELECT {RENAL_NEOPLASIA_SQL} FROM genes g WHERE g.id = :gene_id"),
            {"gene_id": gene.id},
        ).scalar_one()

        # Score breakdown from the materialized view, not a live rescoring of all evidence (#363)
        source_scores = (score_result[2] if score_result else None) or {}
        score_breakdown = {
            name: float(score) if score is not None else 0.0
            for name, score in sorted(source_scores.items())
        }

        return {
            "data": {
                "type": "genes",
                "id": str(gene.id),
                "attributes": {
                    "hgnc_id": gene.hgnc_id,
                    "approved_symbol": gene.approved_symbol,
                    "aliases": gene.aliases or [],
                    "created_at": gene.created_at.isoformat() if gene.created_at else None,
                    "updated_at": gene.updated_at.isoformat() if gene.updated_at else None,
                    # Use actual count from gene_evidence (sources already fetched from there)
                    "evidence_count": len(sources),
                    "evidence_score": float(score_result[1])
                    if score_result and score_result[1] is not None
                    else None,
                    "evidence_tier": score_result[3] if score_result else None,
                    "evidence_group": score_result[4] if score_result else None,
                    "sources": sources,
                    "score_breakdown": score_breakdown,
                    "source_scores": score_result[2] if score_result else {},
                    "renal_neoplasia": renal_neoplasia,
                },
            }
        }

    return await run_in_threadpool(_fetch_gene_detail)


@router.get("/{gene_symbol}/evidence", response_model=dict)
@jsonapi_endpoint(resource_type="evidence", model=GeneEvidence)
async def get_gene_evidence(
    gene_symbol: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Get all evidence for a gene in JSON:API format.
    """
    from app.crud.evidence_transform import transform_evidence_to_jsonapi

    def _fetch_gene_evidence() -> dict[str, Any]:
        gene = (
            db.query(Gene).filter(func.upper(Gene.approved_symbol) == gene_symbol.upper()).first()
        )
        if not gene:
            raise GeneNotFoundError(gene_symbol)

        evidence = db.query(GeneEvidence).filter(GeneEvidence.gene_id == gene.id).all()

        # Scores come from the gene_scores materialized view, like the gene header (#363): a live
        # rescoring ranks the evidence of every gene. A source without a score there (nothing
        # countable, or not refreshed since the evidence was added) reports null.
        source_scores = (
            db.execute(
                text("SELECT source_scores FROM gene_scores WHERE gene_id = :gene_id"),
                {"gene_id": gene.id},
            ).scalar()
            or {}
        )
        normalized_scores: dict[int, float | None] = {
            int(e.id): float(source_scores[e.source_name])
            for e in evidence
            if source_scores.get(e.source_name) is not None
        }

        evidence_data = transform_evidence_to_jsonapi(evidence, gene.id, normalized_scores)

        return {
            "data": evidence_data,
            "meta": {
                "gene_symbol": gene.approved_symbol,
                "gene_id": gene.id,
                "evidence_count": len(evidence_data),
            },
        }

    return await run_in_threadpool(_fetch_gene_evidence)


@router.get("/{gene_symbol}/position-statistics", response_model=dict)
@limiter.limit(LIMIT_NETWORK)  # compute + upstream heavy when uncached
async def get_position_statistics(
    request: Request,
    response: Response,
    gene_symbol: str,
    min_stars: int = Query(1, ge=0, le=4, description="Minimum ClinVar review stars"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Variant-position statistics: P/LP ClinVar vs gnomAD missense (domains, scan, 3D)."""
    from app.services.position_stats_sources import UpstreamError
    from app.services.position_stats_sources import get_position_statistics as compute

    try:
        return await compute(db, gene_symbol, min_stars)
    except UpstreamError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@router.post("/", response_model=dict)
def create_gene(
    gene_in: GeneCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_curator),
) -> dict[str, Any]:
    """
    Create a new gene in JSON:API format.
    """
    from app.crud.gene import gene_crud

    for field in ("approved_symbol", "hgnc_id", "aliases"):
        if "\x00" in "".join(getattr(gene_in, field) or ""):  # PostgreSQL text cannot hold it
            raise ValidationError(field=field, reason="NUL is not allowed")

    # Check if gene already exists
    existing = (
        db.query(Gene)
        .filter(func.upper(Gene.approved_symbol) == gene_in.approved_symbol.upper())
        .first()
    )

    if existing:
        raise ValidationError(
            field="approved_symbol", reason=f"Gene '{gene_in.approved_symbol}' already exists"
        )

    hgnc_id_taken = ValidationError(
        field="hgnc_id", reason=f"Gene with HGNC ID '{gene_in.hgnc_id}' already exists"
    )
    if gene_in.hgnc_id is not None and gene_crud.get_by_hgnc_id(db, gene_in.hgnc_id):
        raise hgnc_id_taken

    # Create gene
    try:
        gene = gene_crud.create(db, gene_in)
    except IntegrityError as e:  # a concurrent request created it
        db.rollback()
        if "hgnc_id" not in str(e.orig):
            raise
        raise hgnc_id_taken from e

    # Format as JSON:API
    result = {
        "data": {
            "type": "genes",
            "id": str(gene.id),
            "attributes": {
                "hgnc_id": gene.hgnc_id,
                "approved_symbol": gene.approved_symbol,
                "aliases": gene.aliases or [],
                "created_at": gene.created_at.isoformat() if gene.created_at else None,
                "updated_at": gene.updated_at.isoformat() if gene.updated_at else None,
                "evidence_count": 0,
                "evidence_score": None,
                "sources": [],
            },
        }
    }
    release_connection(db)  # create() reloads the row after its commit
    return result


@router.post("/hpo-classifications", response_model=HPOClassificationResponse)
async def get_hpo_classifications(
    request: HPOClassificationRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Get HPO clinical classifications for specified genes.

    Fetches classification data from gene_hpo_classifications view, which extracts
    clinical_group, onset_group, and is_syndromic from HPO annotations.

    This endpoint is optimized for network visualization coloring by clinical
    category instead of clustering assignments.

    Performance: <100ms for 1000 genes (cached), <500ms (uncached)

    Args:
        request: List of gene IDs to fetch classifications for
        db: Database session

    Returns:
        HPOClassificationResponse with gene classifications and metadata

    Raises:
        ValidationError: If gene_ids list is invalid (empty or >1000 items)
    """
    start_time = time.time()
    # v2: is_syndromic is null for unassessed genes; skip entries cached as false (#253)
    # v3: clinical groups by frequency x IC (#338); skip entries cached under v1 groups
    ids_digest = hashlib.sha256(",".join(map(str, sorted(request.gene_ids))).encode()).hexdigest()[
        :16
    ]
    cache_key = f"hpo_classifications_v3_{ids_digest}"

    await logger.info(
        "Fetching HPO classifications",
        gene_count=len(request.gene_ids),
        cache_key=cache_key,
    )

    cached = True

    def _fetch_classifications() -> list[dict[str, Any]]:
        nonlocal cached
        cached = False
        result = db.execute(
            text("""
                SELECT
                    gene_id,
                    gene_symbol,
                    clinical_group,
                    onset_group,
                    is_syndromic
                FROM gene_hpo_classifications
                WHERE gene_id = ANY(:gene_ids)
            """),
            {"gene_ids": request.gene_ids},
        )
        rows = [dict(row) for row in result.mappings()]
        release_connection(db)
        return rows

    try:
        rows = await get_cache_service(db).get_or_set(
            cache_key,
            lambda: run_in_threadpool(_fetch_classifications),
            namespace=HPO_CACHE_NAMESPACE,
            ttl=HPO_CACHE_TTL,
        )
    except Exception as e:
        await logger.error(
            "Failed to fetch HPO classifications",
            error=e,
            gene_count=len(request.gene_ids),
        )
        raise

    classifications = [HPOClassificationData(**row) for row in rows]
    fetch_time_ms = round((time.time() - start_time) * 1000, 2)
    await logger.info(
        "Fetched HPO classifications",
        cached=cached,
        requested_genes=len(request.gene_ids),
        returned_classifications=len(classifications),
        fetch_time_ms=fetch_time_ms,
    )
    return {
        "data": classifications,
        "metadata": {
            "cached": cached,
            "gene_count": len(classifications),
            "fetch_time_ms": fetch_time_ms,
        },
    }
