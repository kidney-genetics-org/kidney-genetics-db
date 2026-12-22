"""Startup restores a missing gene_scores as an indexed materialized view, never a plain view."""

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database_init import create_database_views
from app.db import views
from app.db.safe_sql import refresh_materialized_view

KIND = text("SELECT relkind FROM pg_class WHERE oid = to_regclass('gene_scores')")
INDEXES = text("SELECT indexdef FROM pg_indexes WHERE tablename = 'gene_scores' ORDER BY 1")


@pytest.mark.integration
async def test_missing_gene_scores_comes_back_with_its_indexes(db_session: Session) -> None:
    migrated = db_session.execute(INDEXES).scalars().all()
    assert len(migrated) == 3
    db_session.execute(text("DROP MATERIALIZED VIEW gene_scores CASCADE"))
    db_session.commit()

    await create_database_views(db_session)
    assert db_session.execute(KIND).scalar_one() == "m"
    assert db_session.execute(INDEXES).scalars().all() == migrated
    refresh_materialized_view(db_session, "gene_scores", concurrent=False)
    # The cascade took the dependent view along; it is back too
    assert db_session.execute(text("SELECT count(*) FROM gene_list_detailed")).scalar_one() >= 0


@pytest.mark.integration
@pytest.mark.parametrize("index", ["idx_gene_scores_gene_id", "idx_gene_scores_evidence_tier"])
async def test_missing_indexes_of_an_existing_view_are_restored(
    db_session: Session, index: str
) -> None:
    migrated = db_session.execute(INDEXES).scalars().all()
    oid = db_session.execute(text("SELECT 'gene_scores'::regclass::oid")).scalar_one()
    db_session.execute(text(f"DROP INDEX {index}"))
    db_session.commit()
    await create_database_views(db_session)
    assert db_session.execute(INDEXES).scalars().all() == migrated
    # The view itself was not rebuilt
    assert db_session.execute(text("SELECT 'gene_scores'::regclass::oid")).scalar_one() == oid


@pytest.mark.integration
async def test_a_plain_gene_scores_view_is_reported(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import database_init

    errors: list[str] = []

    async def error(message: str, **_: object) -> None:
        errors.append(message)

    monkeypatch.setattr(database_init.logger, "error", error)
    db_session.execute(text("DROP MATERIALIZED VIEW gene_scores CASCADE"))
    db_session.execute(text(f"CREATE VIEW gene_scores AS {views.gene_scores.sqltext}"))
    db_session.commit()
    await create_database_views(db_session)
    assert any("DROP VIEW gene_scores CASCADE" in e for e in errors)
