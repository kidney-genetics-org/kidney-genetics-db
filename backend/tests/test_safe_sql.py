"""Tests for SQL identifier safety utilities."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from app.db import safe_sql
from app.db.safe_sql import refresh_score_views, safe_identifier


@pytest.mark.unit
class TestSafeIdentifier:
    """Verify safe_identifier rejects invalid SQL identifiers."""

    def test_valid_identifier(self):
        assert safe_identifier("gene_scores") == "gene_scores"

    def test_valid_single_word(self):
        assert safe_identifier("genes") == "genes"

    def test_rejects_sql_injection(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("gene_scores; DROP TABLE users")

    def test_rejects_semicolon(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("test;")

    def test_rejects_dash(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("gene-scores")

    def test_rejects_spaces(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("gene scores")

    def test_rejects_uppercase(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("GeneScores")

    def test_rejects_empty_string(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("")

    def test_rejects_too_long(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("a" * 64)

    def test_max_length_63(self):
        assert safe_identifier("a" * 63) == "a" * 63

    def test_rejects_leading_number(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            safe_identifier("1gene")


@pytest.mark.integration
def test_blocking_fallback_logs_why_the_concurrent_refresh_failed(test_engine, monkeypatch):
    """Without its unique index a matview can only be refreshed while blocking readers."""
    logger = MagicMock()
    monkeypatch.setattr(safe_sql, "logger", logger)
    session = MagicMock()
    with test_engine.connect() as conn:
        outer = conn.begin()
        conn.execute(text("CREATE MATERIALIZED VIEW safe_sql_no_index AS SELECT 1 AS x"))

        def execute(statement):
            with conn.begin_nested():
                return conn.execute(statement)

        session.execute.side_effect = execute
        assert refresh_score_views(session, ["safe_sql_no_index"]) is True
        outer.rollback()

    logger.sync_error.assert_not_called()
    fields = logger.sync_warning.call_args.kwargs
    assert fields["view_name"] == "safe_sql_no_index"
    assert "unique index" in fields["error"]


@pytest.mark.integration
async def test_score_refresh_drops_the_cached_tier_counts_of_the_gene_list():
    """They were up to five minutes old after an evidence run."""
    from app.api.endpoints.genes import METADATA_CACHE_KEY, METADATA_CACHE_NAMESPACE
    from app.core.cache_service import get_cache_service

    cache = get_cache_service()
    await cache.set(METADATA_CACHE_KEY, {"max_count": 1}, namespace=METADATA_CACHE_NAMESPACE)
    refresh_score_views(MagicMock(), [])
    assert await cache.get(METADATA_CACHE_KEY, namespace=METADATA_CACHE_NAMESPACE) is None
