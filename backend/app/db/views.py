"""
Database view definitions as ReplaceableObjects.
All views are defined here for centralized management and migration squashing.
"""

from app.db.replaceable_objects import ReplaceableObject

# Tier 1: Base Views (no dependencies)

cache_stats = ReplaceableObject(
    name="cache_stats",
    sqltext="""
    SELECT cache_entries.namespace,
        count(*) AS total_entries,
        sum(COALESCE(cache_entries.data_size, pg_column_size(cache_entries.data)))
            AS total_size_bytes,
        sum(cache_entries.access_count) AS total_accesses,
        avg(cache_entries.access_count) AS avg_accesses,
        count(*) FILTER (WHERE cache_entries.expires_at IS NULL
            OR cache_entries.expires_at > now()) AS active_entries,
        count(*) FILTER (WHERE cache_entries.expires_at IS NOT NULL
            AND cache_entries.expires_at <= now()) AS expired_entries,
        max(cache_entries.last_accessed) AS last_access_time,
        min(cache_entries.created_at) AS oldest_entry,
        max(cache_entries.created_at) AS newest_entry
    FROM cache_entries
    GROUP BY cache_entries.namespace
    """,
    dependencies=[],
)

evidence_source_counts = ReplaceableObject(
    name="evidence_source_counts",
    sqltext="""
    SELECT ge.id AS evidence_id,
        ge.gene_id,
        g.approved_symbol,
        ge.source_name,
        CASE ge.source_name
            WHEN 'PanelApp'::text THEN
                (COALESCE(jsonb_array_length(ge.evidence_data -> 'panels'::text),
                    0))::bigint
            WHEN 'HPO'::text THEN
                ((COALESCE(jsonb_array_length(ge.evidence_data -> 'hpo_terms'::text), 0)
                + COALESCE(jsonb_array_length(ge.evidence_data -> 'diseases'::text),
                    0)))::bigint
            WHEN 'PubTator'::text THEN
                (COALESCE((ge.evidence_data ->> 'publication_count'::text)::integer,
                jsonb_array_length(ge.evidence_data -> 'pmids'::text)))::bigint
            WHEN 'DiagnosticPanels'::text THEN
                -- Laboratories, not panel names: one lab's sub-panels count once
                (COALESCE((ge.evidence_data ->> 'provider_count'::text)::integer,
                jsonb_array_length(ge.evidence_data -> 'providers'::text)))::bigint
            WHEN 'GenCC'::text THEN
                (COALESCE(jsonb_array_length(
                    ge.evidence_data -> 'classifications'::text), 0))::bigint
            WHEN 'ClinGen'::text THEN
                (COALESCE((ge.evidence_data ->> 'assertion_count'::text)::integer,
                    1))::bigint
            WHEN 'Literature'::text THEN
                (COALESCE((ge.evidence_data ->> 'publication_count'::text)::integer,
                jsonb_array_length(ge.evidence_data -> 'publications'::text)))::bigint
            ELSE (0)::bigint
        END AS source_count
    FROM gene_evidence ge
    JOIN genes g ON ge.gene_id = g.id
    """,
    dependencies=[],
)

evidence_classification_weights = ReplaceableObject(
    name="evidence_classification_weights",
    sqltext="""
    WITH gencc_submissions AS (
        -- Two-stage GenCC score (#330, .planning/specs/2026-10-26-gencc-two-stage.md)
        SELECT ge.id AS evidence_id,
            NULLIF(btrim(s.value ->> 'submitter'::text), ''::text) AS submitter,
            NULLIF(btrim(s.value -> 'raw_data'::text ->> 'disease_curie'::text), ''::text) AS disease,
            NULLIF(btrim(s.value -> 'raw_data'::text ->> 'moi_curie'::text), ''::text) AS moi,
            CASE lower(btrim(s.value ->> 'classification'::text))
                WHEN 'definitive' THEN 1.0
                WHEN 'strong' THEN 0.8
                WHEN 'moderate' THEN 0.6
                WHEN 'supportive' THEN 0.5
                WHEN 'limited' THEN 0.4
                WHEN 'disputed evidence' THEN 0.2
                ELSE 0.0
            END AS weight,
            CASE lower(btrim(s.value ->> 'classification'::text))
                WHEN 'definitive' THEN 6
                WHEN 'strong' THEN 5
                WHEN 'moderate' THEN 4
                -- supportive: Orphanet/OMIM's ungraded term (DiStefano 2022, PMC7613247), not an ordinal grade
                WHEN 'limited' THEN 2
                WHEN 'disputed evidence' THEN 1
                WHEN 'no known disease relationship' THEN 0
                WHEN 'refuted evidence' THEN 0
                ELSE NULL  -- unranked: ignored for agreement and conflict
            END AS rank
        FROM gene_evidence ge
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(ge.evidence_data -> 'submissions'::text) = 'array'::text
                THEN ge.evidence_data -> 'submissions'::text
                ELSE '[]'::jsonb
            END) s
        WHERE ge.source_name::text = 'GenCC'::text
    ), gencc_submitters AS (
        -- Counted submitters: ClinGen is a separate source (#282); strongest ranked class each
        SELECT evidence_id, submitter, MAX(rank) AS rank
        FROM gencc_submissions
        WHERE submitter IS NOT NULL AND submitter <> 'ClinGen'::text AND rank IS NOT NULL
        GROUP BY evidence_id, submitter
    ), gencc_groups AS (
        -- DiStefano 2022 (PMC7613247) Level 3: same gene, disease and MOI; strongest class per
        -- counted submitter in each group. Missing disease or MOI never forms a conflict.
        SELECT evidence_id, disease, moi, submitter, MAX(rank) AS rank
        FROM gencc_submissions
        WHERE submitter IS NOT NULL AND submitter <> 'ClinGen'::text AND rank IS NOT NULL
            AND disease IS NOT NULL AND moi IS NOT NULL
        GROUP BY evidence_id, disease, moi, submitter
    ), gencc_conflicts AS (
        -- Limited/Disputed/Refuted/NKDR vs Moderate/Strong/Definitive within one group
        SELECT DISTINCT evidence_id
        FROM gencc_groups
        GROUP BY evidence_id, disease, moi
        HAVING bool_or(rank >= 4) AND bool_or(rank <= 2)
    ), gencc_quality AS (
        SELECT evidence_id, MAX(weight) AS q, MAX(rank) AS top_rank
        FROM gencc_submissions
        GROUP BY evidence_id
    ), gencc_consensus AS (
        SELECT gq.evidence_id,
            gq.q,
            GREATEST(1, COUNT(gs.submitter) FILTER (WHERE gs.rank = gq.top_rank)) AS n
        FROM gencc_quality gq
        LEFT JOIN gencc_submitters gs ON gs.evidence_id = gq.evidence_id
        GROUP BY gq.evidence_id, gq.q, gq.top_rank
    ), gencc_weighted AS (
        SELECT ge.id AS evidence_id,
            g.id AS gene_id,
            g.approved_symbol,
            ge.source_name,
            CASE WHEN gc.evidence_id IS NOT NULL THEN
                GREATEST(0.0,
                    LEAST(1.0, gc.q * (1.0 + 0.1 * ln(gc.n::numeric)))
                    - CASE WHEN gx.evidence_id IS NOT NULL THEN 0.1 ELSE 0.0 END
                )::numeric
            -- Fallback for rows without submissions: MAX of classification weights
            ELSE COALESCE(
                (SELECT MAX(
                    CASE lower(replace(elem.value::text, '"', ''))
                        WHEN 'definitive' THEN 1.0
                        WHEN 'strong' THEN 0.8
                        WHEN 'moderate' THEN 0.6
                        WHEN 'supportive' THEN 0.5
                        WHEN 'limited' THEN 0.4
                        WHEN 'disputed evidence' THEN 0.2
                        WHEN 'no known disease relationship' THEN 0.0
                        ELSE 0.0  -- Unknown = no evidence
                    END
                ) FROM jsonb_array_elements(ge.evidence_data -> 'classifications') elem),
                0.0
            ) END AS classification_weight
        FROM gene_evidence ge
        JOIN genes g ON ge.gene_id = g.id
        LEFT JOIN gencc_consensus gc ON gc.evidence_id = ge.id
        LEFT JOIN gencc_conflicts gx ON gx.evidence_id = ge.id
        WHERE ge.source_name::text = 'GenCC'::text
    ), clingen_weights AS (
        SELECT ge.id AS evidence_id,
            g.id AS gene_id,
            g.approved_symbol,
            ge.source_name,
            CASE
                WHEN jsonb_typeof(ge.evidence_data -> 'classifications'::text) = 'array'::text THEN
                    -- Strongest classification, independent of array order (#279)
                    COALESCE(
                        (SELECT MAX(
                            CASE elem.value #>> '{}'
                                WHEN 'Definitive'::text THEN 1.0
                                WHEN 'Strong'::text THEN 0.8
                                WHEN 'Moderate'::text THEN 0.6
                                WHEN 'Limited'::text THEN 0.4
                                WHEN 'Disputed'::text THEN 0.2
                                WHEN 'No Known Disease Relationship'::text THEN 0.0
                                WHEN 'No Known Disease Relationship*'::text THEN 0.0
                                ELSE 0.0  -- Unknown = no evidence
                            END
                        ) FROM jsonb_array_elements(
                            ge.evidence_data -> 'classifications'::text) elem),
                        0.0
                    )
                WHEN (ge.evidence_data ->> 'classification'::text) IS NOT NULL THEN
                    CASE ge.evidence_data ->> 'classification'::text
                        WHEN 'Definitive'::text THEN 1.0
                        WHEN 'Strong'::text THEN 0.8
                        WHEN 'Moderate'::text THEN 0.6
                        WHEN 'Limited'::text THEN 0.4
                        WHEN 'Disputed'::text THEN 0.2
                        WHEN 'No Known Disease Relationship'::text THEN 0.0
                        WHEN 'No Known Disease Relationship*'::text THEN 0.0
                        ELSE 0.0  -- Unknown = no evidence
                    END
                ELSE 0.0  -- Unknown = no evidence
            END AS classification_weight
        FROM gene_evidence ge
        JOIN genes g ON ge.gene_id = g.id
        WHERE ge.source_name::text = 'ClinGen'::text
    )
    SELECT clingen_weights.evidence_id,
        clingen_weights.gene_id,
        clingen_weights.approved_symbol,
        clingen_weights.source_name,
        clingen_weights.classification_weight
    FROM clingen_weights
    UNION ALL
    SELECT gencc_weighted.evidence_id,
        gencc_weighted.gene_id,
        gencc_weighted.approved_symbol,
        gencc_weighted.source_name,
        gencc_weighted.classification_weight
    FROM gencc_weighted
    """,
    dependencies=[],
)

# Tier 2: Views dependent on Tier 1

evidence_count_percentiles = ReplaceableObject(
    name="evidence_count_percentiles",
    sqltext="""
    SELECT evidence_source_counts.evidence_id,
        evidence_source_counts.gene_id,
        evidence_source_counts.approved_symbol,
        evidence_source_counts.source_name,
        evidence_source_counts.source_count,
        -- cume_dist, not percent_rank: tied minimum counts score > 0, not 0 (#337)
        cume_dist() OVER (
            PARTITION BY evidence_source_counts.source_name
            ORDER BY LN(1.0 + evidence_source_counts.source_count)
        ) AS percentile_score
    FROM evidence_source_counts
    WHERE evidence_source_counts.source_count > 0
    """,
    dependencies=["evidence_source_counts"],
)

evidence_normalized_scores = ReplaceableObject(
    name="evidence_normalized_scores",
    sqltext="""
    SELECT evidence_count_percentiles.evidence_id,
        evidence_count_percentiles.gene_id,
        evidence_count_percentiles.approved_symbol,
        evidence_count_percentiles.source_name,
        evidence_count_percentiles.percentile_score AS normalized_score
    FROM evidence_count_percentiles
    WHERE evidence_count_percentiles.source_name NOT IN ('ClinGen', 'GenCC')
    UNION ALL
    SELECT evidence_classification_weights.evidence_id,
        evidence_classification_weights.gene_id,
        evidence_classification_weights.approved_symbol,
        evidence_classification_weights.source_name,
        evidence_classification_weights.classification_weight AS normalized_score
    FROM evidence_classification_weights
    WHERE evidence_classification_weights.source_name::text = 'ClinGen'::text
    UNION ALL
    SELECT evidence_classification_weights.evidence_id,
        evidence_classification_weights.gene_id,
        evidence_classification_weights.approved_symbol,
        evidence_classification_weights.source_name,
        evidence_classification_weights.classification_weight AS normalized_score
    FROM evidence_classification_weights
    WHERE evidence_classification_weights.source_name::text = 'GenCC'::text
    """,
    dependencies=["evidence_count_percentiles", "evidence_classification_weights"],
)

# Tier 3: Views dependent on Tier 2

combined_evidence_scores = ReplaceableObject(
    name="combined_evidence_scores",
    sqltext="""
    SELECT evidence_normalized_scores.evidence_id,
        evidence_normalized_scores.gene_id,
        evidence_normalized_scores.approved_symbol,
        evidence_normalized_scores.source_name,
        evidence_normalized_scores.source_name AS display_name,
        evidence_normalized_scores.normalized_score,
        'pipeline'::text AS source_type
    FROM evidence_normalized_scores
    """,
    dependencies=["evidence_normalized_scores"],
)

evidence_summary_view = ReplaceableObject(
    name="evidence_summary_view",
    sqltext="""
    SELECT ge.id,
        ge.gene_id,
        g.approved_symbol,
        g.hgnc_id,
        ge.source_name,
        ge.evidence_data,
        COALESCE(ces.normalized_score, 0::double precision) AS normalized_score,
        gc.classification,
        gc.updated_at AS last_curated
    FROM gene_evidence ge
    JOIN genes g ON ge.gene_id = g.id
    LEFT JOIN combined_evidence_scores ces ON ge.id = ces.evidence_id
    LEFT JOIN gene_curations gc ON g.id = gc.gene_id
    """,
    dependencies=["combined_evidence_scores"],
)

# Tier 4: Final aggregation view

gene_scores = ReplaceableObject(
    name="gene_scores",
    object_type="MATERIALIZED VIEW",
    sqltext="""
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
    """,
    dependencies=["combined_evidence_scores"],
    indexes=[
        "CREATE UNIQUE INDEX idx_gene_scores_gene_id ON gene_scores (gene_id)",
        "CREATE INDEX idx_gene_scores_percentage_score ON gene_scores (percentage_score)",
        "CREATE INDEX idx_gene_scores_evidence_tier ON gene_scores (evidence_tier)",
    ],
)

# STRING PPI percentiles view for global percentile calculation
string_ppi_percentiles = ReplaceableObject(
    name="string_ppi_percentiles",
    sqltext="""
    SELECT
        ga.gene_id,
        g.approved_symbol,
        CAST(ga.annotations->'ppi_score' AS FLOAT) as ppi_score,
        PERCENT_RANK() OVER (
            ORDER BY CAST(ga.annotations->'ppi_score' AS FLOAT)
        ) AS percentile_rank
    FROM gene_annotations ga
    JOIN genes g ON g.id = ga.gene_id
    WHERE ga.annotations ? 'ppi_score'
      AND ga.annotations->>'ppi_score' IS NOT NULL
      AND ga.annotations->>'ppi_score' != 'null'
      AND CAST(ga.annotations->>'ppi_score' AS FLOAT) > 0
    """,
    dependencies=[],
)


# New views for database views migration (issue #16)

gene_list_detailed = ReplaceableObject(
    name="gene_list_detailed",
    sqltext="""
    SELECT
        -- Core gene fields from simplified schema
        g.id::bigint AS gene_id,
        g.hgnc_id::text AS hgnc_id,
        g.approved_symbol::text AS gene_symbol,
        g.aliases::text[] AS alias_symbols,
        -- Score fields from gene_scores view
        COALESCE(gs.raw_score, 0.0)::float8 AS total_score,
        COALESCE(gs.percentage_score, 0.0)::float8 AS percentage_score,
        CASE
            WHEN gs.percentage_score >= 80 THEN 'High'
            WHEN gs.percentage_score >= 50 THEN 'Medium'
            WHEN gs.percentage_score >= 20 THEN 'Low'
            ELSE 'Unknown'
        END::text AS classification,
        -- Evidence counts
        COALESCE(gs.source_count, 0)::integer AS source_count,
        COALESCE(
            (SELECT array_agg(DISTINCT source_name ORDER BY source_name)
             FROM gene_evidence
             WHERE gene_id = g.id),
            '{}'::text[]
        )::text[] AS sources,
        -- Annotation counts
        COALESCE(
            (SELECT COUNT(DISTINCT source)::integer
             FROM gene_annotations
             WHERE gene_id = g.id),
            0
        )::integer AS annotation_count,
        COALESCE(
            (SELECT array_agg(DISTINCT source ORDER BY source)
             FROM gene_annotations
             WHERE gene_id = g.id),
            '{}'::text[]
        )::text[] AS annotation_sources,
        -- Timestamps
        g.created_at::timestamptz AS created_at,
        g.updated_at::timestamptz AS updated_at
    FROM genes g
    LEFT JOIN gene_scores gs ON g.id = gs.gene_id
    """,
    dependencies=["gene_scores"],
)

admin_logs_filtered = ReplaceableObject(
    name="admin_logs_filtered",
    sqltext="""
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
    dependencies=[],
)

datasource_metadata_panelapp = ReplaceableObject(
    name="datasource_metadata_panelapp",
    sqltext="""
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
    dependencies=[],
)

datasource_metadata_gencc = ReplaceableObject(
    name="datasource_metadata_gencc",
    sqltext="""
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
    dependencies=[],
)

genes_current = ReplaceableObject(
    name="genes_current",
    sqltext="""
    SELECT *
    FROM genes
    WHERE valid_to = 'infinity'::timestamptz
    """,
    dependencies=[],
)

gene_hpo_classifications = ReplaceableObject(
    name="gene_hpo_classifications",
    sqltext="""
    SELECT
        g.id AS gene_id,
        g.approved_symbol AS gene_symbol,
        ga.annotations->'classification'->'clinical_group'->>'primary' AS clinical_group,
        ga.annotations->'classification'->'onset_group'->>'primary' AS onset_group,
        -- NULL when not assessed (no HPO annotation or no phenotypes), not FALSE (#253)
        (ga.annotations->'classification'->'syndromic_assessment'->>'is_syndromic')::boolean
            AS is_syndromic
    FROM genes g
    LEFT JOIN gene_annotations ga ON g.id = ga.gene_id AND ga.source = 'hpo'
    """,
    dependencies=[],
)

# Dashboard source distribution views
source_distribution_hpo = ReplaceableObject(
    name="source_distribution_hpo",
    sqltext="""
    SELECT
        jsonb_array_length(evidence_data->'hpo_terms') as hpo_term_count,
        COUNT(*) as gene_count
    FROM gene_evidence
    WHERE source_name = 'HPO'
        AND evidence_data->'hpo_terms' IS NOT NULL
    GROUP BY 1
    ORDER BY 1 DESC
    """,
    dependencies=[],
)

source_distribution_gencc = ReplaceableObject(
    name="source_distribution_gencc",
    sqltext="""
    SELECT
        jsonb_array_elements_text(evidence_data->'classifications') as classification,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'GenCC'
        AND evidence_data->'classifications' IS NOT NULL
    GROUP BY 1
    ORDER BY 2 DESC
    """,
    dependencies=[],
)

source_distribution_clingen = ReplaceableObject(
    name="source_distribution_clingen",
    sqltext="""
    SELECT
        jsonb_array_elements_text(evidence_data->'classifications') as classification,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'ClinGen'
        AND evidence_data->'classifications' IS NOT NULL
    GROUP BY 1
    ORDER BY 2 DESC
    """,
    dependencies=[],
)

source_distribution_diagnosticpanels = ReplaceableObject(
    name="source_distribution_diagnosticpanels",
    sqltext="""
    SELECT
        jsonb_array_elements_text(evidence_data->'providers') as provider,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'DiagnosticPanels'
        AND evidence_data->'providers' IS NOT NULL
    GROUP BY 1
    ORDER BY 2 DESC
    """,
    dependencies=[],
)

source_distribution_panelapp = ReplaceableObject(
    name="source_distribution_panelapp",
    sqltext="""
    SELECT
        jsonb_array_elements_text(evidence_data->'evidence_levels') as evidence_level,
        COUNT(DISTINCT gene_id) as gene_count
    FROM gene_evidence
    WHERE source_name = 'PanelApp'
        AND evidence_data->'evidence_levels' IS NOT NULL
    GROUP BY 1
    ORDER BY 1 DESC
    """,
    dependencies=[],
)

source_distribution_pubtator = ReplaceableObject(
    name="source_distribution_pubtator",
    sqltext="""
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
    dependencies=[],
)

# Hybrid source views for DiagnosticPanels and Literature management
v_diagnostic_panel_providers = ReplaceableObject(
    name="v_diagnostic_panel_providers",
    sqltext="""
    SELECT
        jsonb_array_elements_text(evidence_data->'providers') as provider_name,
        COUNT(DISTINCT gene_id) as gene_count,
        MAX(updated_at) as last_updated
    FROM gene_evidence
    WHERE source_name = 'DiagnosticPanels'
    GROUP BY provider_name
    ORDER BY gene_count DESC
    """,
    dependencies=[],
)

v_literature_publications = ReplaceableObject(
    name="v_literature_publications",
    sqltext="""
    SELECT
        jsonb_array_elements_text(evidence_data->'publications') as pmid,
        COUNT(DISTINCT gene_id) as gene_count,
        MAX(updated_at) as last_updated
    FROM gene_evidence
    WHERE source_name = 'Literature'
    GROUP BY pmid
    ORDER BY gene_count DESC
    """,
    dependencies=[],
)

# Initial views for base migration (001_modern_complete_schema.py)
# IMPORTANT: Only include views that are NOT created by dedicated migrations
INITIAL_VIEWS = [
    # Core infrastructure views
    cache_stats,
    evidence_source_counts,
    evidence_classification_weights,
    string_ppi_percentiles,
    admin_logs_filtered,
    datasource_metadata_panelapp,
    datasource_metadata_gencc,
    # Hybrid source management views (managed by view system, not dedicated migration)
    v_diagnostic_panel_providers,
    v_literature_publications,
    # Scoring pipeline views (Tier 2-5)
    evidence_count_percentiles,
    evidence_normalized_scores,
    combined_evidence_scores,
    evidence_summary_view,
    gene_scores,
    gene_list_detailed,
]

# Dashboard source distribution views
# Created by migration: 8f42e6080805_add_dashboard_source_distribution_views.py
DASHBOARD_VIEWS = [
    source_distribution_hpo,
    source_distribution_gencc,
    source_distribution_clingen,
    source_distribution_diagnosticpanels,
    source_distribution_panelapp,
    source_distribution_pubtator,
]

# HPO classification view
# Created by migration: d2f24d1ed798_add_gene_hpo_classifications_view_for_.py
HPO_CLASSIFICATION_VIEWS = [
    gene_hpo_classifications,
]

# Views that depend on temporal versioning columns (valid_to)
# Created by migration: f5ee05ff38aa_add_genes_current_view.py
TEMPORAL_VIEWS = [
    genes_current,
]

# List of all views in dependency order (for runtime use after all migrations)
ALL_VIEWS = INITIAL_VIEWS + DASHBOARD_VIEWS + HPO_CLASSIFICATION_VIEWS + TEMPORAL_VIEWS
