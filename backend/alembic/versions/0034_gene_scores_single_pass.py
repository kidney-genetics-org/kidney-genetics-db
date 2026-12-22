"""Score every evidence row once per gene_scores refresh

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-22

gene_scores counted the active sources in ten separate subqueries over
combined_evidence_scores, so each refresh ranked all evidence eleven times (and
its cost estimate made PostgreSQL JIT-compile it, for most of the runtime). It
now reads the scores once into a materialized CTE. Columns, types, rows and
indexes are unchanged, so nothing is rescored.

Dependent views are recreated from their live definitions, as in 0014, whose
helper and previous definition are reused. Downgrade restores the latter.
"""

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

# Must match app/db/views.py.
_SINGLE_PASS = """
    -- combined_evidence_scores ranks every evidence row, so it is read once
    WITH evidence_scores AS MATERIALIZED (
        SELECT gene_id, source_name, normalized_score
        FROM combined_evidence_scores
    ), active_sources AS (
        SELECT COUNT(DISTINCT source_name) AS total
        FROM evidence_scores
    ), source_scores_per_gene AS (
        SELECT g.id AS gene_id,
               g.approved_symbol,
               g.hgnc_id,
               es.source_name,
               MAX(es.normalized_score) AS source_score
        FROM genes g
        INNER JOIN evidence_scores es ON g.id = es.gene_id
        GROUP BY g.id, g.approved_symbol, g.hgnc_id, es.source_name
    ), gene_totals AS (
        SELECT gene_id,
               approved_symbol,
               hgnc_id,
               COUNT(DISTINCT source_name) AS source_count,
               SUM(source_score) AS raw_score,
               -- Sum of scores divided by total possible sources, as percentage.
               -- Global divisor on purpose: rewards breadth across sources (#333,
               -- .planning/specs/2026-10-21-scoring-percentile-divisor.md)
               SUM(source_score) / (SELECT total FROM active_sources) * 100 AS percentage_score,
               jsonb_object_agg(source_name, ROUND(source_score::numeric, 4)) AS source_scores,
               bool_or(source_name IN ('ClinGen', 'GenCC', 'PanelApp', 'DiagnosticPanels'))
                   AS has_assertion
        FROM source_scores_per_gene
        GROUP BY gene_id, approved_symbol, hgnc_id
    )
    SELECT gene_id,
           approved_symbol,
           hgnc_id,
           source_count,
           source_count AS evidence_count,  -- Alias for backward compatibility
           raw_score,
           percentage_score,
           -- Source breakdown
           source_scores,
           -- Total active sources for reference
           (SELECT total FROM active_sources) AS total_active_sources,
           -- Evidence tier classification. Established support and above need a
           -- gene-disease assertion source; count-only sources cap at preliminary (#450)
           CASE
               WHEN NOT has_assertion AND percentage_score >= 10 THEN 'preliminary_evidence'
               WHEN source_count >= 4 AND percentage_score >= 50 THEN 'comprehensive_support'
               WHEN source_count >= 3 AND percentage_score >= 35 THEN 'multi_source_support'
               WHEN source_count >= 2 AND percentage_score >= 20 THEN 'established_support'
               WHEN percentage_score >= 10 THEN 'preliminary_evidence'
               WHEN percentage_score > 0 THEN 'minimal_evidence'
               ELSE 'no_evidence'
           END AS evidence_tier,
           -- Evidence group classification
           CASE
               WHEN source_count >= 2 AND has_assertion AND percentage_score >= 20
                   THEN 'well_supported'
               WHEN percentage_score > 0 THEN 'emerging_evidence'
               ELSE 'insufficient'
           END AS evidence_group
    FROM gene_totals
    """


def _tier_gate():
    return op.get_context().script.get_revision("0014").module


def upgrade() -> None:
    _tier_gate()._replace(_SINGLE_PASS)


def downgrade() -> None:
    _tier_gate()._replace(_tier_gate()._ASSERTION_GATED)
