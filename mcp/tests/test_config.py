"""Tests for runtime configuration."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from kidney_genetics_mcp.config import Settings, get_settings


def test_defaults() -> None:
    settings = Settings()
    assert settings.api_base_url == "http://localhost:8000"
    assert settings.port == 8789
    assert settings.max_response_chars_cap == 80000
    assert settings.rate_limit_global_rps == 10.0
    assert settings.mode_char_budgets == {
        "minimal": 4000,
        "compact": 12000,
        "standard": 24000,
        "full": 48000,
    }
    assert settings.allowed_origins == ["https://claude.ai", "https://claude.com"]


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KGDB_MCP_API_BASE_URL", "http://backend:8000")
    monkeypatch.setenv("KGDB_MCP_PORT", "9999")
    monkeypatch.setenv("KGDB_MCP_RATE_LIMIT_GLOBAL_RPS", "42.5")
    settings = Settings()
    assert settings.api_base_url == "http://backend:8000"
    assert settings.port == 9999
    assert settings.rate_limit_global_rps == 42.5


def test_csv_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "KGDB_MCP_ALLOWED_ORIGINS", "https://a.example, https://b.example ,"
    )
    settings = Settings()
    assert settings.allowed_origins == ["https://a.example", "https://b.example"]


def test_get_settings_cached() -> None:
    get_settings.cache_clear()
    first = get_settings()
    second = get_settings()
    assert first is second


def test_retired_variables_in_env_file_do_not_stop_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # .env.example shipped both until they were removed as never read.
    (tmp_path / ".env").write_text(
        "KGDB_MCP_PROTOCOL_VERSION=2025-11-25\n"
        "KGDB_MCP_DEFAULT_RESPONSE_MODE=compact\n"
        "KGDB_MCP_PORT=9998\n"
    )
    monkeypatch.chdir(tmp_path)
    assert Settings().port == 9998


def test_env_example_lists_exactly_the_settings_that_exist() -> None:
    example = Path(__file__).resolve().parents[1] / ".env.example"
    names = {
        line.split("=", 1)[0].removeprefix("KGDB_MCP_").lower()
        for line in example.read_text().splitlines()
        if line.startswith("KGDB_MCP_")
    }
    assert names == set(Settings.model_fields) - {"mode_char_budgets"}


def test_limits_too_small_to_answer_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KGDB_MCP_MAX_RESPONSE_CHARS_CAP", "500")
    with pytest.raises(ValidationError):
        Settings()
