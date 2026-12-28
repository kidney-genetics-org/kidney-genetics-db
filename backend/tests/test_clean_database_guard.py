"""make db-clean must not wipe records people entered through TRUNCATE genes (#26)."""

import importlib.util
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    _add_evidence,
    _add_gene,
    _alembic,
    baseline_db,
)
from tests.test_migration_gene_disease_associations import INSERT, _user

_SPEC = importlib.util.spec_from_file_location(
    "clean_database", Path(__file__).resolve().parents[1] / "scripts" / "clean_database.py"
)
clean_database = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(clean_database)

# table -> insert; every one references genes, directly or through another table
HUMAN_ENTERED = {
    "gene_disease_associations": None,
    "gene_no_association_assessments": (
        "INSERT INTO gene_no_association_assessments (gene_id, rationale, sources_checked, "
        "non_kidney_entities, external_id, external_url) "
        "VALUES (:g, 'none found', '[]', '[]', 'x', 'https://example.org')"
    ),
    "curation_report": (
        "INSERT INTO curation_report (gene_id, kind, message) VALUES (:g, 'problem', 'm')"
    ),
    "volunteer_application": (
        "INSERT INTO volunteer_application (gene_id, name, email, motivation) "
        "VALUES (:g, 'n', 'n@example.org', 'm')"
    ),
    "review_assignments": (
        "INSERT INTO review_assignments (batch_number, clinical_group, reviewer_id, gene_id, "
        "due_at) VALUES (1, 'cakut', (SELECT id FROM users LIMIT 1), :g, now())"
    ),
}


@pytest.fixture
def seeded(baseline_db, monkeypatch):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "head")
    with engine.begin() as conn:
        gene, user = _add_gene(conn, "CLEAN1"), _user(conn, "clean")
        _add_evidence(conn, gene, "PanelApp", {"panels": [1]})
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
    monkeypatch.setattr(clean_database.settings, "DATABASE_URL", SecretStr(url))
    return engine, gene, user


def _count(conn, table: str) -> int:
    return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


@pytest.mark.integration
def test_refuses_for_every_human_entered_table_and_changes_nothing(seeded):
    engine, gene, user = seeded
    for table, insert in HUMAN_ENTERED.items():
        with engine.begin() as conn:
            if insert:
                conn.execute(text(insert), {"g": gene})
            else:
                conn.execute(
                    INSERT,
                    {
                        "g": gene,
                        "u": user,
                        "d": "MONDO:0005300",
                        "s": "draft",
                        "r": None,
                        "p": None,
                        "c": '["PMID:1"]',
                    },
                )
        with pytest.raises(SystemExit) as refusal:
            clean_database.clean_database()
        assert f"{table} (1)" in str(refusal.value)
        with engine.begin() as conn:
            assert (
                _count(conn, "genes") == _count(conn, "gene_evidence") == _count(conn, table) == 1
            )
            conn.execute(text(f"DELETE FROM {table}"))


@pytest.mark.integration
def test_new_tables_that_reference_genes_are_protected(seeded):
    engine, gene, _ = seeded
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE added_later (gene_id bigint REFERENCES genes(id))"))
        conn.execute(text("INSERT INTO added_later VALUES (:g)"), {"g": gene})
    with pytest.raises(SystemExit, match=r"added_later \(1\)"):
        clean_database.clean_database()


@pytest.mark.integration
def test_refuses_when_people_uploaded_evidence(seeded):
    """Panel and literature files uploaded by hand are not fetched again."""
    engine, _, user = seeded
    with engine.begin() as conn:
        for uploaded_by in (user, None):  # the seeder's own uploads have no user
            conn.execute(
                text(
                    "INSERT INTO static_evidence_uploads (source_id, file_name, file_path, "
                    "uploaded_by) VALUES ((SELECT min(id) FROM static_sources), 'f', 'f', :u)"
                ),
                {"u": uploaded_by},
            )
    with pytest.raises(SystemExit, match=r"static_evidence_uploads \(1\)"):
        clean_database.clean_database()
    with engine.begin() as conn:
        assert _count(conn, "gene_evidence") == 1
        conn.execute(text("DELETE FROM static_evidence_uploads WHERE uploaded_by IS NOT NULL"))
    clean_database.clean_database()
    with engine.begin() as conn:
        assert _count(conn, "gene_evidence") == 0


@pytest.mark.integration
def test_cleans_genes_and_scores_when_nothing_else_is_there(seeded):
    engine, _, _ = seeded
    clean_database.clean_database()
    with engine.begin() as conn:
        for table in ("genes", "gene_evidence", "gene_scores", "gene_annotations_summary"):
            assert _count(conn, table) == 0
        assert _count(conn, "users") == 1
