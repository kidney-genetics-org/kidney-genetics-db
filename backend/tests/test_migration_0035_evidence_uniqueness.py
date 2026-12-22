"""Migration 0035: one evidence row per gene and source, nothing lost on the way."""

import subprocess

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    _add_gene,
    _alembic,
    baseline_db,
)

ADD = text(
    "INSERT INTO gene_evidence (gene_id, source_name, source_detail, evidence_data, updated_at) "
    "VALUES (:g, 'PubTator', :d, jsonb_build_object('publication_count', CAST(:n AS int)), :at) "
    "RETURNING id"
)
STORED = "SELECT id, source_detail FROM gene_evidence ORDER BY id"


@pytest.fixture
def duplicated(baseline_db):  # noqa: F811
    """0034 database: gene A with three PubTator rows, gene B with one."""
    engine, url = baseline_db
    _alembic(url, "upgrade", "0034")
    with engine.begin() as conn:
        a, b = _add_gene(conn, "G35A"), _add_gene(conn, "G35B")
        ids = [
            conn.execute(ADD, {"g": g, "d": d, "n": n, "at": at}).scalar_one()
            for g, d, n, at in (
                (a, "PubTator: 9 publications", 9, "2026-03-01"),  # most recently updated
                (a, "PubTator: 7 publications", 7, "2026-02-01"),
                (a, None, 1, "2026-02-01"),
                (b, "PubTator: 5 publications", 5, "2026-01-01"),
            )
        ]
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
        before = conn.execute(text("SELECT * FROM gene_evidence ORDER BY id")).all()
    return engine, url, {"a": a, "ids": ids, "before": before}


@pytest.mark.integration
def test_newest_row_stays_and_the_others_can_be_restored(duplicated):
    engine, url, seed = duplicated
    newest, second, third, other = seed["ids"]
    with engine.begin() as conn:  # something outside the app reads one of the unused views
        conn.execute(text("CREATE VIEW g35_ext AS SELECT * FROM source_distribution_hpo"))

    _alembic(url, "upgrade", "0035")
    with engine.begin() as conn:
        assert [r.id for r in conn.execute(text(STORED))] == [newest, other]
        archived = conn.execute(
            text("SELECT id, kept_id, evidence_data FROM gene_evidence_duplicates ORDER BY id")
        ).all()
        assert archived == [
            (second, newest, {"publication_count": 7}),
            (third, newest, {"publication_count": 1}),
        ]
        # Scores follow without waiting for the next pipeline run: B now ranks 1 of 2, not 2 of 4
        score = "SELECT percentage_score FROM gene_scores WHERE approved_symbol = 'G35B'"
        assert conn.execute(text(score)).scalar_one() == 50
        views = conn.execute(text("SELECT viewname FROM pg_views")).scalars().all()
        assert "source_distribution_hpo" in views  # still used by g35_ext
        assert "source_distribution_gencc" not in views
    with pytest.raises(IntegrityError, match="uq_gene_evidence_gene_source"):
        with engine.begin() as conn:
            conn.execute(ADD, {"g": seed["a"], "d": "other detail", "n": 3, "at": "2026-04-01"})

    _alembic(url, "downgrade", "0034")
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT * FROM gene_evidence ORDER BY id")).all()
        assert rows == seed["before"]
        views = conn.execute(text("SELECT viewname FROM pg_views")).scalars().all()
        assert {"source_distribution_hpo", "source_distribution_gencc"} <= set(views)
    _alembic(url, "upgrade", "0035")


@pytest.mark.integration
def test_downgrade_refuses_rather_than_lose_an_archived_row(duplicated):
    engine, url, seed = duplicated
    _alembic(url, "upgrade", "0035")
    with engine.begin() as conn:  # a later run stores the same detail as an archived row
        conn.execute(
            text(
                "UPDATE gene_evidence SET source_detail = 'PubTator: 7 publications' WHERE id = :i"
            ),
            {"i": seed["ids"][0]},
        )
    with pytest.raises(subprocess.CalledProcessError) as err:
        _alembic(url, "downgrade", "0034")
    assert b"cannot downgrade 0035: 1 rows" in err.value.stderr
    with engine.begin() as conn:
        count = conn.execute(text("SELECT count(*) FROM gene_evidence_duplicates")).scalar_one()
        assert count == 2
