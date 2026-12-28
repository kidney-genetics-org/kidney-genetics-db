"""0037: publish claim and Zenodo deposition of data releases."""

import subprocess

import pytest
from sqlalchemy import text

from tests.test_audit_migration_views import _alembic, baseline_db  # noqa: F401 - a fixture

STATUSES = "SELECT version, status FROM data_releases ORDER BY version"


@pytest.mark.integration
def test_upgrade_downgrade_upgrade_keeps_releases(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "0037")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO data_releases (version, status, publish_started_at,"
                " zenodo_deposition_id) VALUES ('2026.1', 'published', NULL, 7),"
                " ('2026.2', 'publishing', now(), 8), ('2026.3', 'draft', NULL, NULL)"
            )
        )

    # Without the deposition, publishing 2026.2 again could mint a second DOI
    with pytest.raises(subprocess.CalledProcessError):
        _alembic(url, "downgrade", "-1")

    with engine.begin() as conn:
        conn.execute(text("UPDATE data_releases SET zenodo_deposition_id = NULL"))
    _alembic(url, "downgrade", "-1")
    expected = [("2026.1", "published"), ("2026.2", "draft"), ("2026.3", "draft")]
    with engine.connect() as conn:
        assert [tuple(row) for row in conn.execute(text(STATUSES))] == expected

    _alembic(url, "upgrade", "head")
    with engine.connect() as conn:
        assert [tuple(row) for row in conn.execute(text(STATUSES))] == expected
