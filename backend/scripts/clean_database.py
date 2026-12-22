#!/usr/bin/env python
"""Clean all data from database while keeping structure."""

from sqlalchemy import Connection, create_engine, inspect, text

from app.core.config import settings
from app.db.views import ALL_VIEWS

# Rebuilt by the pipelines (uploaded evidence is checked separately)
REBUILDABLE = {
    "annotation_history",
    "data_source_progress",
    "gene_annotations",
    "gene_curations",
    "gene_evidence",
    "genes",
}


def _with_referencing_tables(conn: Connection, tables: set[str]) -> set[str]:
    """The tables plus every table that TRUNCATE ... CASCADE on them would also empty."""
    inspector = inspect(conn)
    references = {
        table: {fk["referred_table"] for fk in inspector.get_foreign_keys(table)}
        for table in inspector.get_table_names()
    }
    reached = set(tables)
    while more := {t for t, refs in references.items() if refs & reached} - reached:
        reached |= more
    return reached


def clean_database() -> None:
    engine = create_engine(settings.DATABASE_URL.get_secret_value())
    # One transaction: either every table is emptied or none is
    with engine.begin() as conn:
        tables = sorted(_with_referencing_tables(conn, REBUILDABLE))
        # Anything not known to be rebuildable may hold records people entered (#26)
        protected = {}
        for table in set(tables) - REBUILDABLE:
            if count := conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one():
                protected[table] = count
        # Uploaded files end up in gene_evidence and, unlike the seed files, are not read again
        uploads = "SELECT count(*) FROM static_evidence_uploads WHERE uploaded_by IS NOT NULL"
        if count := conn.execute(text(uploads)).scalar_one():
            protected["static_evidence_uploads"] = count
        if protected:
            listing = ", ".join(f"{table} ({n})" for table, n in sorted(protected.items()))
            raise SystemExit(
                "Refusing to clean the database: emptying the gene tables would also delete "
                f"records or uploaded evidence that cannot be rebuilt: {listing}. "
                "Back them up and remove these rows first. Nothing was changed."
            )
        conn.execute(text(f"TRUNCATE TABLE {', '.join(tables)}"))
        for view in ALL_VIEWS:
            if view.object_type == "MATERIALIZED VIEW":
                conn.execute(text(f"REFRESH MATERIALIZED VIEW {view.name}"))
    print(f"  ✓ Emptied {', '.join(tables)}")


if __name__ == "__main__":
    clean_database()
