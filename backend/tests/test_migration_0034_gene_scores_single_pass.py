"""Migration 0034 rewrites the gene_scores query; no score, type or index may change."""

import json

import pytest
from sqlalchemy import text

from app.db import views
from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    _add_evidence,
    _add_gene,
    _alembic,
    _assert_view_matches_canonical,
    baseline_db,
)

DIFF = (
    "SELECT count(*) FROM ((TABLE gene_scores EXCEPT ALL TABLE before) "
    "UNION ALL (TABLE before EXCEPT ALL TABLE gene_scores)) d"
)
COLUMNS = (
    "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
    "WHERE attrelid = 'gene_scores'::regclass AND attnum > 0 ORDER BY attnum"
)
INDEXES = "SELECT indexdef FROM pg_indexes WHERE tablename = 'gene_scores' ORDER BY 1"

# symbol -> evidence rows; chosen to reach every tier, NULLs and unscored rows
EVIDENCE = {
    "G34NONE": [],
    "G34UNSCORED": [("PanelApp", {}), ("Unknown", {"panels": [1]})],
    "G34ZERO": [("ClinGen", {"classifications": ["Refuted"]}), ("GenCC", {})],
    "G34NULLS": [("PubTator", {"publication_count": None}), ("GenCC", {"classifications": []})],
    "G34LOW": [("ClinGen", {"classification": "Limited"})],
    "G34SOFT": [("HPO", {"hpo_terms": [1, 2, 3]}), ("PubTator", {"publication_count": 90})],
    "G34TWO": [("PanelApp", {"panels": [1, 2]}), ("PubTator", {"pmids": ["1", "2"]})],
    "G34ASSERTED": [
        ("ClinGen", {"classifications": ["Definitive"]}),
        ("GenCC", {"classifications": ["Definitive"]}),
    ],
    "G34FOUR": [
        ("ClinGen", {"classifications": ["Definitive"]}),
        ("GenCC", {"classifications": ["Strong"]}),
        ("HPO", {"diseases": [1]}),
        ("Literature", {"publications": ["1"]}),
    ],
    "G34ALL": [
        ("ClinGen", {"classifications": ["Definitive", "Limited"]}),
        ("GenCC", {"classifications": ["Definitive"]}),
        ("HPO", {"hpo_terms": list(range(9))}),
        ("PanelApp", {"panels": [1, 2, 3]}),
        ("PubTator", {"publication_count": 100}),
        ("DiagnosticPanels", {"providers": ["A", "B"]}),
        ("Literature", {"publications": ["1"]}),
    ],
}


@pytest.mark.integration
def test_rows_types_and_indexes_unchanged(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "0033")
    with engine.begin() as conn:
        for symbol, rows in EVIDENCE.items():
            gene = _add_gene(conn, symbol)
            for source, data in rows:
                _add_evidence(conn, gene, source, data)
        conn.execute(text("UPDATE genes SET hgnc_id = NULL WHERE approved_symbol = 'G34TWO'"))
        # Two rows of one source are still possible here: the higher one counts
        conn.execute(
            text(
                "INSERT INTO gene_evidence (gene_id, source_name, source_detail, evidence_data) "
                "SELECT id, 'PubTator', 'second', CAST(:d AS jsonb) FROM genes "
                "WHERE approved_symbol = 'G34SOFT'"
            ),
            {"d": json.dumps({"publication_count": 1})},
        )
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
        conn.execute(text("CREATE TABLE before AS TABLE gene_scores"))
        columns = conn.execute(text(COLUMNS)).all()
        indexes = conn.execute(text(INDEXES)).scalars().all()
        tiers = set(conn.execute(text("SELECT evidence_tier FROM before")).scalars())
        assert len(tiers) == 6, tiers  # each branch of the tier CASE is exercised

    for direction, revision in (("upgrade", "0034"), ("downgrade", "0033"), ("upgrade", "0034")):
        _alembic(url, direction, revision)
        with engine.begin() as conn:
            assert conn.execute(text(DIFF)).scalar_one() == 0
            assert conn.execute(text(COLUMNS)).all() == columns
            assert conn.execute(text(INDEXES)).scalars().all() == indexes
            listed = conn.execute(text("SELECT count(*) FROM gene_list_detailed")).scalar_one()
            assert listed == len(EVIDENCE)
            conn.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY gene_scores"))

    with engine.begin() as conn:
        _assert_view_matches_canonical(conn, views.gene_scores)
        plan = conn.execute(text(f"EXPLAIN {views.gene_scores.sqltext}")).scalars().all()
        # The percentile ranking runs once, however often its result is used (it was 11 times)
        assert sum("WindowAgg" in line for line in plan) == 1


@pytest.mark.integration
def test_no_evidence_gives_no_rows(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "0034")
    with engine.begin() as conn:
        _add_gene(conn, "G34EMPTY")
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
        assert conn.execute(text("SELECT count(*) FROM gene_scores")).scalar_one() == 0
