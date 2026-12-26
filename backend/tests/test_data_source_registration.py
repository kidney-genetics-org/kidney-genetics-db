"""Re-registering sources at startup must not lose an interrupted run's checkpoint."""

import pytest
from sqlalchemy.orm import sessionmaker

from app.core import startup
from app.core.datasource_config import DATA_SOURCE_CONFIG
from app.models.progress import DataSourceProgress, SourceStatus

CHECKPOINT = {
    "last_page": 1200,
    "mode": "full",
    "sort": "date desc",
    "count": 54321,
    "retry_pages": [{"sort": "score desc", "count": 54000, "pages": [3, 9]}],
    "query_hash": "abc",
    "updated_at": "2026-01-02T03:04:05+00:00",
    "run_started_at": "2026-01-01T00:00:00+00:00",
    "dirty": True,
}


@pytest.fixture
def pubtator_row(db_session, monkeypatch):
    """The PubTator row as a run leaves it: the checkpoint replaced the config metadata."""
    # Sessions of the code under test join the test's transaction
    factory = sessionmaker(
        bind=db_session.connection(), join_transaction_mode="create_savepoint", autoflush=False
    )

    def get_db():
        yield factory()

    monkeypatch.setattr(startup, "get_db", get_db)
    row = db_session.query(DataSourceProgress).filter_by(source_name="PubTator").first()
    if row is None:
        row = DataSourceProgress(source_name="PubTator")
        db_session.add(row)
    row.status = SourceStatus.running
    row.progress_metadata = dict(CHECKPOINT)
    db_session.flush()
    return row


def test_checkpoint_survives_a_restart(db_session, pubtator_row):
    startup.register_data_sources()

    db_session.refresh(pubtator_row)
    metadata = pubtator_row.progress_metadata
    assert {k: metadata.get(k) for k in CHECKPOINT} == CHECKPOINT
    assert metadata["auto_update"] == DATA_SOURCE_CONFIG["PubTator"]["auto_update"]


def test_stale_running_reset_spares_sources_running_in_the_worker(db_session, pubtator_row):
    startup.reset_stale_running_status(running_in_worker={"PubTator": "job"})
    db_session.refresh(pubtator_row)
    assert pubtator_row.status == SourceStatus.running

    startup.reset_stale_running_status()
    db_session.refresh(pubtator_row)
    assert pubtator_row.status == SourceStatus.paused
