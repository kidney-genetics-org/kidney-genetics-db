"""Session defaults of the application's own engine."""

from sqlalchemy import text

from app.core.database import engine


def test_jit_is_off_and_idle_transactions_time_out(test_engine):
    with engine.connect() as conn:
        assert conn.execute(text("SHOW jit")).scalar() == "off"
        assert conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar() == "30s"
