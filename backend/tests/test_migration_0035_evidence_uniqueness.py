"""Migration 0035: one evidence row per gene and source, nothing lost on the way."""

import json
import os
import subprocess
import sys

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.gene import Gene, GeneEvidence
from app.pipeline.sources.unified.diagnostic_panels import DiagnosticPanelsSource
from app.pipeline.sources.unified.literature import LiteratureSource
from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    BACKEND,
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


def _panels(provider: str, *panels: str, hgnc: str = "HGNC:1") -> dict:
    """evidence_data of one provider's upload."""
    return {
        "panels": sorted(panels),
        "providers": [provider],
        "panel_count": len(panels),
        "provider_count": 1,
        "hgnc_ids": [hgnc],
        "provider_panels": {provider: sorted(panels)},
    }


def _papers(details: dict, hgnc_ids: list) -> dict:
    return {
        "publications": sorted(details),
        "publication_count": len(details),
        "publication_details": details,
        "hgnc_ids": hgnc_ids,
    }


BOTH_LABS = {
    "panels": ["B1", "N1"],
    "providers": ["Blueprint", "Natera"],
    "panel_count": 2,
    "provider_count": 2,
    "hgnc_ids": ["HGNC:1"],
    "provider_panels": {"Blueprint": ["B1"], "Natera": ["N1"]},
}
PAPERS = {pmid: {"title": f"Paper {pmid}"} for pmid in ("1", "2", "3")}
TWO_PAPERS = {pmid: PAPERS[pmid] for pmid in ("1", "2")}

# symbol -> (source, evidence_data oldest first, merged evidence_data, source_detail)
UPLOADS = {
    "G35LABS": (
        "DiagnosticPanels",
        [_panels("Blueprint", "Cystic"), _panels("Natera", "Renasight", hgnc="HGNC:2")],
        {
            "panels": ["Cystic", "Renasight"],
            "providers": ["Blueprint", "Natera"],
            "panel_count": 2,
            "provider_count": 2,
            "hgnc_ids": ["HGNC:1", "HGNC:2"],
            "provider_panels": {"Blueprint": ["Cystic"], "Natera": ["Renasight"]},
        },
        "DiagnosticPanels: 2 panels from Blueprint, Natera",
    ),
    # Three rows, the oldest without provider_panels, one provider twice
    "G35LEGACY": (
        "DiagnosticPanels",
        [
            {"panels": ["P1", "P2"], "providers": ["Blueprint"], "panel_count": 2, "note": "old"},
            _panels("Blueprint", "P2", "P3"),
            _panels("Natera", "N1"),
        ],
        {
            "note": "old",
            "panels": ["N1", "P1", "P2", "P3"],
            "providers": ["Blueprint", "Natera"],
            "panel_count": 4,
            "provider_count": 2,
            "hgnc_ids": ["HGNC:1"],
            "provider_panels": {"Blueprint": ["P1", "P2", "P3"], "Natera": ["N1"]},
        },
        "DiagnosticPanels: 4 panels from Blueprint, Natera",
    ),
    # The newest row does not say whose panels are whose: no attribution is made up
    "G35UNATTRIBUTED": (
        "DiagnosticPanels",
        [_panels("Blueprint", "B1"), {"panels": ["X1", "X2"], "providers": ["Fulgent", "Natera"]}],
        {
            "panels": ["B1", "X1", "X2"],
            "providers": ["Blueprint", "Fulgent", "Natera"],
            "panel_count": 3,
            "provider_count": 3,
            "hgnc_ids": ["HGNC:1"],
            "provider_panels": {"Blueprint": ["B1"]},
        },
        "DiagnosticPanels: 3 panels from Blueprint, Fulgent, Natera",
    ),
    "G35EMPTY": (
        "DiagnosticPanels",
        [
            _panels("Blueprint", "B1"),
            {
                "panels": None,
                "providers": None,
                "provider_count": 0,
                "provider_panels": {"Natera": None},
            },
            {},
        ],
        {
            "panels": ["B1"],
            "providers": ["Blueprint", "Natera"],
            "panel_count": 1,
            "provider_count": 2,
            "hgnc_ids": ["HGNC:1"],
            "provider_panels": {"Blueprint": ["B1"], "Natera": []},
        },
        "DiagnosticPanels: 1 panels from Blueprint, Natera",
    ),
    "G35PAPERS": (
        "Literature",
        [
            _papers({"111": {"title": "Old title"}, "222": {"title": "Second"}}, ["HGNC:4"]),
            _papers({"111": {"title": "New title"}, "333": {"title": "Third"}}, ["HGNC:5"]),
        ],
        _papers(
            {
                "111": {"title": "New title"},
                "222": {"title": "Second"},
                "333": {"title": "Third"},
            },
            ["HGNC:4", "HGNC:5"],
        ),
        "Literature: 3 publications",
    ),
    "G35PAPERNULL": (
        "Literature",
        [
            _papers({"111": {"title": None, "journal": "Kidney Int"}}, ["nan"]),
            {
                "publications": None,
                "publication_count": 0,
                "publication_details": None,
                "hgnc_ids": None,
            },
        ],
        _papers({"111": {"title": None, "journal": "Kidney Int"}}, []),
        "Literature: Unknown... (Kidney Int)",
    ),
    # An older row already has everything, so the merged source_detail equals its own
    "G35LABSUPERSET": (
        "DiagnosticPanels",
        [BOTH_LABS, _panels("Natera", "N1")],
        BOTH_LABS,
        "DiagnosticPanels: 2 panels from Blueprint, Natera",
    ),
    "G35LABSUPERSET3": (
        "DiagnosticPanels",
        [_panels("Blueprint", "B1"), BOTH_LABS, _panels("Natera", "N1")],
        BOTH_LABS,
        "DiagnosticPanels: 2 panels from Blueprint, Natera",
    ),
    "G35PAPERSUPERSET": (
        "Literature",
        [_papers(PAPERS, []), _papers(TWO_PAPERS, [])],
        _papers(PAPERS, []),
        "Literature: 3 publications",
    ),
    "G35PAPERSUPERSET3": (
        "Literature",
        [_papers(PAPERS, []), _papers(TWO_PAPERS, []), _papers({"3": PAPERS["3"]}, [])],
        _papers(PAPERS, []),
        "Literature: 3 publications",
    ),
}
ALL_ROWS = "SELECT * FROM gene_evidence ORDER BY id"


@pytest.fixture
def uploads(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "0034")
    with engine.begin() as conn:
        for symbol, (source, stored, merged, detail) in UPLOADS.items():
            gene = _add_gene(conn, symbol)
            for day, data in enumerate(stored, start=1):
                conn.execute(
                    text(
                        "INSERT INTO gene_evidence (gene_id, source_name, source_detail, "
                        "evidence_data, updated_at) VALUES (:g, :s, :t, CAST(:d AS jsonb), :at)"
                    ),
                    {
                        "g": gene,
                        "s": source,
                        "t": detail if data == merged else f"upload {day}",
                        "d": json.dumps(data),
                        "at": f"2026-01-{day:02d}",
                    },
                )
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_scores"))
        before = conn.execute(text(ALL_ROWS)).all()
    return engine, url, before


@pytest.mark.integration
def test_uploaded_evidence_is_merged_not_dropped(uploads):
    engine, url, before = uploads
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "0035"],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": url},
        check=True,
        capture_output=True,
        text=True,
    )
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT g.approved_symbol, e.evidence_data, e.source_detail, e.updated_at "
                "FROM gene_evidence e JOIN genes g ON g.id = e.gene_id"
            )
        ).all()
        assert len(rows) == len(UPLOADS)
        for symbol, data, detail, updated_at in rows:
            source, stored, merged, expected_detail = UPLOADS[symbol]
            assert (symbol, data, detail) == (symbol, merged, expected_detail)
            assert updated_at.day == len(stored)
            assert f"0035: merged {len(stored)} {source} rows of gene {symbol} " in result.stderr, (
                result.stderr
            )
        # Every original is kept, including the rows that were merged into
        archived = conn.execute(text("SELECT id FROM gene_evidence_duplicates ORDER BY id"))
        assert archived.scalars().all() == [r.id for r in before]
        labs = "SELECT source_count FROM evidence_source_counts WHERE approved_symbol = 'G35LABS'"
        assert conn.execute(text(labs)).scalar_one() == 2
        score = "SELECT source_scores ->> 'DiagnosticPanels' FROM gene_scores"
        assert conn.execute(text(f"{score} WHERE approved_symbol = 'G35LEGACY'")).scalar_one()

    _alembic(url, "downgrade", "0034")
    with engine.begin() as conn:
        assert conn.execute(text(ALL_ROWS)).all() == before
    _alembic(url, "upgrade", "0035")
    with engine.begin() as conn:
        again = dict(
            conn.execute(
                text(
                    "SELECT g.approved_symbol, e.evidence_data "
                    "FROM gene_evidence e JOIN genes g ON g.id = e.gene_id"
                )
            ).all()
        )
        assert again == {symbol: merged for symbol, (_, _, merged, _) in UPLOADS.items()}


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "symbol", ["G35LABS", "G35LEGACY", "G35LABSUPERSET3", "G35PAPERS", "G35PAPERSUPERSET3"]
)
async def test_expected_merge_equals_uploading_in_sequence(db_session, symbol):
    source_name, (first, *later), merged, detail = UPLOADS[symbol]
    gene = Gene(approved_symbol=symbol, hgnc_id=f"HGNC:{symbol}")
    db_session.add(gene)
    db_session.flush()
    row = GeneEvidence(gene_id=gene.id, source_name=source_name, evidence_data=first)
    db_session.add(row)
    db_session.flush()
    source = {"DiagnosticPanels": DiagnosticPanelsSource, "Literature": LiteratureSource}[
        source_name
    ](db_session=db_session)
    for upload in later:
        await source.store_evidence(
            db_session, {symbol: upload}, "upload", gene_ids={symbol: gene.id}
        )
    assert (row.evidence_data, row.source_detail) == (merged, detail)


@pytest.mark.integration
def test_downgrade_keeps_what_was_uploaded_after_the_merge(uploads):
    engine, url, before = uploads
    _alembic(url, "upgrade", "0035")
    later = json.dumps({"providers": ["Blueprint", "Natera", "Invitae"]})
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE gene_evidence SET evidence_data = CAST(:d AS jsonb), updated_at = now() "
                "WHERE gene_id = (SELECT id FROM genes WHERE approved_symbol = 'G35LABS')"
            ),
            {"d": later},
        )
    _alembic(url, "downgrade", "0034")
    with engine.begin() as conn:
        rows = conn.execute(text(ALL_ROWS)).all()
        assert [r.id for r in rows] == [r.id for r in before]
        changed = [(new, old) for new, old in zip(rows, before, strict=True) if new != old]
        assert len(changed) == 1
        assert changed[0][0].evidence_data == json.loads(later)
