"""A killed restore leaves plaintext SQL behind; the next start removes it."""

from unittest.mock import MagicMock

from app.core import startup
from app.core.config import settings
from app.services.backup_service import _locked_directory


async def test_startup_deletes_files_of_an_interrupted_restore(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "BACKUP_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "USE_ARQ_WORKER", False)
    monkeypatch.setattr(startup, "get_db", lambda: iter([MagicMock()]))
    for step in ("validate_dependencies", "register_data_sources", "cleanup_orphaned_sources"):
        monkeypatch.setattr(startup, step, lambda: None)
    monkeypatch.setattr(startup, "reset_stale_running_status", lambda **_: None)
    old, active = tmp_path / ".restore_old", tmp_path / ".restore_active"
    for path in (old, active):
        path.mkdir()
        (path / "dump.sql").write_text("users")

    with _locked_directory(active):  # a restore of another process
        startup.run_startup_tasks()

    assert [p.name for p in tmp_path.iterdir()] == [active.name]
