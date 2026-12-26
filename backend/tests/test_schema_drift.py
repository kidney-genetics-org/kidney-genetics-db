"""A migrated database matches the models (alembic check) and app/db/views.py."""

import pytest
from sqlalchemy import text

from app.db.replaceable_objects import topological_sort
from app.db.views import ALL_VIEWS
from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    _alembic,
    _assert_view_matches_canonical,
    baseline_db,
)

MATVIEWS = [v for v in ALL_VIEWS if v.object_type == "MATERIALIZED VIEW"]


@pytest.mark.integration
def test_head_matches_models_and_views(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "head")
    _alembic(url, "check")  # exits non-zero when autogenerate would find a difference

    with engine.begin() as conn:
        relations = "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
        found = conn.execute(text(f"{relations} AND relkind IN ('v', 'm')")).scalars()
        assert set(found) == {v.name for v in ALL_VIEWS}
        for view in ALL_VIEWS:
            _assert_view_matches_canonical(conn, view)

        index_names = "SELECT indexdef FROM pg_indexes WHERE tablename = :v ORDER BY indexname"
        migrated = {
            v.name: conn.execute(text(index_names), {"v": v.name}).scalars().all() for v in MATVIEWS
        }
        # Recreating the views from code keeps what REFRESH ... CONCURRENTLY needs
        for view in topological_sort(ALL_VIEWS):
            conn.execute(text(view.replace_statement()))
        for view in MATVIEWS:
            assert migrated[view.name], view.name
            assert (
                conn.execute(text(index_names), {"v": view.name}).scalars().all()
                == migrated[view.name]
            )
            conn.execute(text(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view.name}"))
