"""One evidence row per gene and source; drop redundant indexes and unused views

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-22

Every source means to keep one gene_evidence row per gene, but the unique key included
source_detail, which changes between runs ("PubTator: 12 publications") and may be
NULL, so concurrent runs or uploads could store a gene twice. The key is now
(gene_id, source_name). Where duplicates exist, the most recently updated row stays:

- DiagnosticPanels and Literature rows come from uploaded files that nothing fetches
  again, and duplicates complement each other. The other rows are merged into the one
  that stays, as if the files had been uploaded one after the other.
- Rows of fetched sources are not merged; the next run rebuilds them.

The removed rows, and the originals of merged ones, are kept unchanged in
gene_evidence_duplicates (kept_id names the row that stayed). The score matviews are
then refreshed.

Also dropped: indexes whose columns are the leading columns of another index
(mostly "ix_<table>_id" next to the primary key), and nine views nothing reads,
left over from endpoints that now query the tables. A view that something else in
the database depends on is left in place.

Downgrade restores the archived rows, except those of since-deleted genes, and
refuses if one no longer fits the old key. A merged row that was updated after the
upgrade keeps its current content, which already includes the other rows.
Downgrading and then upgrading again brings back archived evidence that was deleted
after the first upgrade.
"""

import json
import logging
from itertools import groupby
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

ROW = (
    "id, gene_id, source_name, source_detail, evidence_data, evidence_date, created_at, updated_at"
)

# index name -> (table, column)
REDUNDANT_INDEXES = {
    "ix_annotation_history_id": ("annotation_history", "id"),
    "ix_annotation_sources_id": ("annotation_sources", "id"),
    "ix_backup_jobs_id": ("backup_jobs", "id"),
    "ix_cache_entries_id": ("cache_entries", "id"),
    "ix_data_releases_id": ("data_releases", "id"),
    "ix_data_source_progress_id": ("data_source_progress", "id"),
    "ix_gene_annotations_id": ("gene_annotations", "id"),
    "ix_gene_curations_id": ("gene_curations", "id"),
    "ix_gene_evidence_id": ("gene_evidence", "id"),
    "ix_gene_normalization_log_id": ("gene_normalization_log", "id"),
    "ix_gene_normalization_staging_id": ("gene_normalization_staging", "id"),
    "ix_genes_id": ("genes", "id"),
    "ix_pipeline_runs_id": ("pipeline_runs", "id"),
    "ix_schema_versions_id": ("schema_versions", "id"),
    "ix_static_evidence_uploads_id": ("static_evidence_uploads", "id"),
    "ix_static_source_audit_id": ("static_source_audit", "id"),
    "ix_static_sources_id": ("static_sources", "id"),
    "ix_system_logs_id": ("system_logs", "id"),
    "ix_system_settings_id": ("system_settings", "id"),
    "ix_users_id": ("users", "id"),
    # Leading column of unique_gene_source, idx_cache_entries_namespace_key and
    # ix_review_assignments_reviewer_state
    "ix_gene_annotations_gene_id": ("gene_annotations", "gene_id"),
    "idx_cache_entries_namespace": ("cache_entries", "namespace"),
    "ix_review_assignments_reviewer_id": ("review_assignments", "reviewer_id"),
}

UNUSED_VIEWS = {
    "admin_logs_filtered": """
    SELECT
        sl.id::bigint,
        sl.timestamp::timestamptz,
        sl.level::text,
        sl.logger::text,
        sl.message::text,
        sl.request_id::text,
        sl.user_id::bigint,
        u.email::text AS user_email,
        sl.ip_address::text,
        sl.user_agent::text,
        sl.path::text,
        sl.method::text,
        sl.status_code::integer,
        sl.duration_ms::float8,
        sl.error_type::text,
        -- Extract additional fields from context JSONB
        sl.context->>'action' AS action,
        sl.context->>'endpoint' AS endpoint,
        -- Add commonly used computed fields
        CASE
            WHEN sl.status_code < 400 THEN 'success'
            WHEN sl.status_code < 500 THEN 'client_error'
            ELSE 'server_error'
        END::text AS status_category,
        DATE(sl.timestamp) AS log_date,
        EXTRACT(HOUR FROM sl.timestamp)::integer AS log_hour
    FROM system_logs sl
    LEFT JOIN users u ON sl.user_id = u.id
    WHERE sl.path IS NOT NULL  -- Only API logs
    """,
    "datasource_metadata_panelapp": """
    SELECT
        ge.gene_id::bigint,
        g.approved_symbol::text AS gene_symbol,
        ge.evidence_data->>'source'::text AS source_region,
        jsonb_array_length(COALESCE(ge.evidence_data->'panels', '[]'::jsonb))::integer
            AS panel_count,
        ge.evidence_data->'panels' AS panels,
        COALESCE((ge.evidence_data->>'confidence_level')::float, 0.0)::float8 AS max_confidence,
        ge.evidence_data->>'moi'::text AS mode_of_inheritance,
        ge.created_at::timestamptz,
        ge.updated_at::timestamptz
    FROM gene_evidence ge
    JOIN genes g ON g.id = ge.gene_id
    WHERE ge.source_name = 'PanelApp'
    """,
    "datasource_metadata_gencc": """
    SELECT
        ge.gene_id::bigint,
        g.approved_symbol::text AS gene_symbol,
        jsonb_array_length(
            COALESCE(ge.evidence_data->'classifications', '[]'::jsonb))::integer
            AS classification_count,
        ge.evidence_data->'classifications' AS classifications,
        ge.evidence_data->>'disease_id'::text AS disease_id,
        ge.evidence_data->>'disease_title'::text AS disease_title,
        ge.created_at::timestamptz,
        ge.updated_at::timestamptz
    FROM gene_evidence ge
    JOIN genes g ON g.id = ge.gene_id
    WHERE ge.source_name = 'GenCC'
    """,
    "source_distribution_hpo": """
    SELECT
        jsonb_array_length(evidence_data->'hpo_terms') as hpo_term_count,
        COUNT(*) as gene_count
    FROM gene_evidence
    WHERE source_name = 'HPO'
        AND evidence_data->'hpo_terms' IS NOT NULL
    GROUP BY 1
    ORDER BY 1 DESC
    """,
    "source_distribution_gencc": """
    SELECT
        jsonb_array_elements_text(evidence_data->'classifications') as classification,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'GenCC'
        AND evidence_data->'classifications' IS NOT NULL
    GROUP BY 1
    ORDER BY 2 DESC
    """,
    "source_distribution_clingen": """
    SELECT
        jsonb_array_elements_text(evidence_data->'classifications') as classification,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'ClinGen'
        AND evidence_data->'classifications' IS NOT NULL
    GROUP BY 1
    ORDER BY 2 DESC
    """,
    "source_distribution_diagnosticpanels": """
    SELECT
        jsonb_array_elements_text(evidence_data->'providers') as provider,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'DiagnosticPanels'
        AND evidence_data->'providers' IS NOT NULL
    GROUP BY 1
    ORDER BY 2 DESC
    """,
    "source_distribution_panelapp": """
    SELECT
        jsonb_array_elements_text(evidence_data->'evidence_levels') as evidence_level,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'PanelApp'
        AND evidence_data->'evidence_levels' IS NOT NULL
    GROUP BY 1
    ORDER BY 1 DESC
    """,
    "source_distribution_pubtator": """
    SELECT
        CAST(evidence_data->>'publication_count' AS INTEGER) as publication_count,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'PubTator'
        AND evidence_data->>'publication_count' IS NOT NULL
    GROUP BY 1
    ORDER BY 1 DESC
    LIMIT 20
    """,
}


def _texts(value: Any) -> set[str]:
    """The entries of a JSON array as text; empty for null or a missing key."""
    entries = value if isinstance(value, list) else []
    return {str(v) for v in entries if v is not None and v != ""}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _attribution(data: dict[str, Any]) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """Panels per provider, then the providers and panels an old row does not attribute."""
    attributed = {k: _texts(v) for k, v in _object(data.get("provider_panels")).items()}
    providers = _texts(data.get("providers")) - set(attributed)
    panels = _texts(data.get("panels")).difference(*attributed.values())
    if len(providers) == 1:  # the only candidate for the remaining panels
        attributed[providers.pop()] = panels
        panels = set()
    return attributed, providers, panels


def _merge_panels(older: dict[str, Any], newer: dict[str, Any]) -> dict[str, Any]:
    """Same result as DiagnosticPanelsSource.merge_provider_panels for the newer upload."""
    attributed, providers, panels = _attribution(older)
    new_attributed, new_providers, new_panels = _attribution(newer)
    if providers and providers <= set(new_attributed):
        panels = set()  # the newer row says which panels those providers have
    for provider, provider_panels in new_attributed.items():
        attributed[provider] = attributed.get(provider, set()) | provider_panels
    all_panels = set().union(panels, new_panels, *attributed.values())
    all_providers = providers | new_providers | set(attributed)
    return {
        **older,
        **newer,
        "provider_panels": {k: sorted(v) for k, v in sorted(attributed.items())},
        "panels": sorted(all_panels),
        "providers": sorted(all_providers),
        "panel_count": len(all_panels),
        "provider_count": len(all_providers),
        "hgnc_ids": sorted(_texts(older.get("hgnc_ids")) | _texts(newer.get("hgnc_ids"))),
    }


def _merge_publications(older: dict[str, Any], newer: dict[str, Any]) -> dict[str, Any]:
    publications = _texts(older.get("publications")) | _texts(newer.get("publications"))
    details = dict(_object(older.get("publication_details")))
    for publication, detail in _object(newer.get("publication_details")).items():
        details[publication] = detail or details.get(publication, detail)
    # Older uploads stored an empty HGNC cell as "nan"
    hgnc_ids = (_texts(older.get("hgnc_ids")) | _texts(newer.get("hgnc_ids"))) - {"nan"}
    return {
        **older,
        **newer,
        "publications": sorted(publications),
        "publication_count": len(publications),
        "publication_details": details,
        "hgnc_ids": sorted(hgnc_ids),
    }


def _panels_detail(data: dict[str, Any]) -> str:
    providers = data["providers"]
    if not providers:
        return f"DiagnosticPanels: {data['panel_count']} panels, 0 providers"
    more = f" (+{len(providers) - 3} more)" if len(providers) > 3 else ""
    return f"DiagnosticPanels: {data['panel_count']} panels from {', '.join(providers[:3])}{more}"


def _publications_detail(data: dict[str, Any]) -> str:
    publications = data["publications"]
    detail = data["publication_details"].get(publications[0]) if len(publications) == 1 else None
    if isinstance(detail, dict):
        title = str(detail.get("title") or "Unknown")
        return f"Literature: {title[:50]}... ({detail.get('journal') or 'Unknown Journal'})"
    return f"Literature: {len(publications)} publications"


# Sources fed by uploads: how to merge two rows, and the source_detail of the result
UPLOADED = {
    "DiagnosticPanels": (_merge_panels, _panels_detail),
    "Literature": (_merge_publications, _publications_detail),
}


def _merge_uploaded_duplicates() -> None:
    """Merge the rows of a gene into the one that stays, after archiving its original."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            """
            SELECT e.id, e.gene_id, e.source_name, e.evidence_data, g.approved_symbol
            FROM (SELECT *, count(*) OVER (PARTITION BY gene_id, source_name) AS n
                  FROM gene_evidence WHERE source_name IN ('DiagnosticPanels', 'Literature')) e
            JOIN genes g ON g.id = e.gene_id
            WHERE e.n > 1
            ORDER BY e.gene_id, e.source_name, e.updated_at, e.id
            """
        )
    ).all()
    for (_, source), group in groupby(rows, key=lambda r: (r.gene_id, r.source_name)):
        duplicates = list(group)
        kept = duplicates[-1]  # the newest, as in the ranking that removes the others
        merge, describe = UPLOADED[source]
        data = _object(duplicates[0].evidence_data)
        for row in duplicates[1:]:
            data = merge(data, _object(row.evidence_data))
        bind.execute(
            sa.text(
                f"INSERT INTO gene_evidence_duplicates ({ROW}, kept_id) "
                f"SELECT {ROW}, id FROM gene_evidence WHERE id = :id"
            ),
            {"id": kept.id},
        )
        # updated_at stays: downgrade sees by it whether the row changed since
        bind.execute(
            sa.text(
                "UPDATE gene_evidence SET evidence_data = CAST(:data AS jsonb), "
                "source_detail = :detail WHERE id = :id"
            ),
            {"data": json.dumps(data), "detail": describe(data)[:255], "id": kept.id},
        )
        logger.warning(
            "0035: merged %s %s rows of gene %s into row %s",
            len(duplicates),
            source,
            kept.approved_symbol,
            kept.id,
        )


def _refresh_scores() -> None:
    op.execute("REFRESH MATERIALIZED VIEW gene_scores")
    op.execute("REFRESH MATERIALIZED VIEW source_overlap_statistics")


def upgrade() -> None:
    # No evidence may be written between removing duplicates and adding the constraint
    op.execute("LOCK TABLE gene_evidence IN ACCESS EXCLUSIVE MODE")
    op.create_table(
        "gene_evidence_duplicates",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("gene_id", sa.BigInteger(), nullable=False),
        sa.Column("source_name", sa.String(100), nullable=False),
        sa.Column("source_detail", sa.String(255), nullable=True),
        sa.Column("evidence_data", JSONB(), nullable=False),
        sa.Column("evidence_date", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kept_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "archived_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    # Before the merge: a merged source_detail can equal that of a row not removed yet
    op.execute("ALTER TABLE gene_evidence DROP CONSTRAINT IF EXISTS gene_evidence_source_idx")
    _merge_uploaded_duplicates()
    moved = op.get_bind().execute(
        sa.text(
            f"""
            WITH ranked AS (
                SELECT id AS dup_id, first_value(id) OVER (
                    PARTITION BY gene_id, source_name ORDER BY updated_at DESC, id DESC
                ) AS kept_id
                FROM gene_evidence
            ), removed AS (
                DELETE FROM gene_evidence USING ranked
                WHERE id = dup_id AND dup_id <> kept_id
                RETURNING gene_evidence.*, kept_id
            )
            INSERT INTO gene_evidence_duplicates ({ROW}, kept_id)
            SELECT {ROW}, kept_id FROM removed
            """
        )
    )
    op.create_unique_constraint(
        "uq_gene_evidence_gene_source", "gene_evidence", ["gene_id", "source_name"]
    )
    if moved.rowcount:
        logger.info("0035: moved %s rows to gene_evidence_duplicates", moved.rowcount)
        _refresh_scores()

    for index in REDUNDANT_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {index}")
    for view in UNUSED_VIEWS:
        op.execute(
            f"""
            DO $$ BEGIN
                DROP VIEW IF EXISTS {view};
            EXCEPTION WHEN dependent_objects_still_exist THEN
                RAISE NOTICE 'keeping view {view}: other objects depend on it';
            END $$
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    op.execute("LOCK TABLE gene_evidence IN ACCESS EXCLUSIVE MODE")
    op.drop_constraint("uq_gene_evidence_gene_source", "gene_evidence", type_="unique")
    op.create_unique_constraint(
        "gene_evidence_source_idx", "gene_evidence", ["gene_id", "source_name", "source_detail"]
    )
    # Merged rows get their original back, unless they were updated since the upgrade
    unmerged = bind.execute(
        sa.text(
            """
            UPDATE gene_evidence e
            SET evidence_data = d.evidence_data, source_detail = d.source_detail
            FROM gene_evidence_duplicates d
            WHERE d.id = e.id AND d.updated_at = e.updated_at
            """
        )
    ).rowcount
    restorable = (
        "FROM gene_evidence_duplicates WHERE gene_id IN (SELECT id FROM genes) "
        "AND id NOT IN (SELECT id FROM gene_evidence)"
    )
    expected = bind.execute(sa.text(f"SELECT count(*) {restorable}")).scalar_one()
    restored = bind.execute(
        sa.text(
            f"INSERT INTO gene_evidence ({ROW}) SELECT {ROW} {restorable} ON CONFLICT DO NOTHING"
        )
    ).rowcount
    if restored != expected:
        raise RuntimeError(
            f"cannot downgrade 0035: {expected - restored} rows of gene_evidence_duplicates "
            "now equal a current row's gene, source and detail"
        )
    op.drop_table("gene_evidence_duplicates")
    if restored or unmerged:
        _refresh_scores()

    for index, (table, column) in REDUNDANT_INDEXES.items():
        op.create_index(index, table, [column], if_not_exists=True)
    existing = set(sa.inspect(bind).get_view_names())
    for view, sql in UNUSED_VIEWS.items():
        if view not in existing:
            op.execute(f"CREATE VIEW {view} AS {sql}")
