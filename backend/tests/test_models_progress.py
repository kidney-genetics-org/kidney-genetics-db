"""Tests for DataSourceProgress model schema alignment."""

import pytest
from sqlalchemy.dialects.postgresql import JSONB

from app.models.progress import DataSourceProgress


@pytest.mark.unit
class TestDataSourceProgressModel:
    def test_progress_metadata_is_jsonb(self):
        col = DataSourceProgress.__table__.columns["metadata"]
        assert isinstance(col.type, JSONB), (
            f"metadata column should be JSONB, got {type(col.type).__name__}"
        )

    def test_progress_metadata_maps_to_metadata_column(self):
        col = DataSourceProgress.__table__.columns["metadata"]
        assert col.name == "metadata", (
            "Python attr progress_metadata should map to DB column 'metadata'"
        )

    def test_public_metadata_counts_the_pages_to_retry(self):
        entries = [
            {"sort": "date desc", "count": 90, "pages": [3, 7]},
            {"sort": "score desc", "count": 80, "pages": [5]},
        ]
        checkpoint = {
            "last_page": 9,
            "sort": "date desc",
            "count": 90,
            "run_started_at": None,
            "dirty": True,
        }
        row = DataSourceProgress(progress_metadata={**checkpoint, "retry_pages": entries})
        assert row.to_dict()["metadata"] == {**checkpoint, "retry_page_count": 3}
        assert row.progress_metadata["retry_pages"] == entries  # the checkpoint itself is untouched

    @pytest.mark.parametrize("waiting", [{"last_page": 19, "mode": "full"}, None])
    def test_public_metadata_tells_only_whether_a_full_run_is_interrupted(self, waiting):
        row = DataSourceProgress(progress_metadata={"interrupted_full": waiting})
        assert row.to_dict()["metadata"] == {"interrupted_full": waiting is not None}

    @pytest.mark.parametrize("retry_pages", [[], [{}], [{"pages": None}], None])
    def test_public_metadata_tolerates_missing_retry_details(self, retry_pages):
        row = DataSourceProgress(progress_metadata={"retry_pages": retry_pages})
        assert row.to_dict()["metadata"] == {"retry_page_count": 0}
