"""The live-contract check finds drift the MCP would notice, and nothing else."""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SERVICES = _ROOT / "src" / "kidney_genetics_mcp" / "services"


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(_ROOT / "scripts"))
    for name in ("check_live_contract", "gen_contract"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import check_live_contract

    return check_live_contract


@pytest.fixture
def live() -> dict[str, Any]:
    text = (_ROOT / "contract" / "openapi.snapshot.json").read_text(encoding="utf-8")
    spec: dict[str, Any] = json.loads(text)
    return spec


def _run(check: ModuleType, live: dict[str, Any], tmp_path: Path) -> int:
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(live), encoding="utf-8")
    status: int = check.main([str(path)])
    return status


def test_same_contract_passes(
    check: ModuleType, live: dict[str, Any], tmp_path: Path
) -> None:
    assert _run(check, live, tmp_path) == 0


def test_changes_outside_the_consumed_contract_are_ignored(
    check: ModuleType, live: dict[str, Any], tmp_path: Path
) -> None:
    live["info"]["version"] = "99.0.0"
    live["paths"]["/api/admin/new"] = {"post": {}}
    live["components"]["schemas"]["Unrelated"] = {"type": "object"}
    operation = live["paths"]["/api/genes/"]["get"]
    operation["summary"] = operation["description"] = "reworded"
    operation["parameters"].reverse()
    live["components"]["schemas"]["ReleaseList"]["description"] = "reworded"
    # A new parameter a client may leave out, with a schema of its own.
    live["components"]["schemas"]["Shape"] = {"enum": ["a", "b"]}
    operation["parameters"].append(
        {
            "name": "shape",
            "in": "query",
            "schema": {"$ref": "#/components/schemas/Shape"},
        }
    )
    assert _run(check, live, tmp_path) == 0


def _remove_path(live: dict[str, Any]) -> None:
    del live["paths"]["/api/statistics/summary"]


def _lower_page_size(live: dict[str, Any]) -> None:
    for parameter in live["paths"]["/api/genes/"]["get"]["parameters"]:
        if parameter["name"] == "page[size]":
            parameter["schema"]["maximum"] = 50


def _rename_tier(live: dict[str, Any]) -> None:
    for parameter in live["paths"]["/api/genes/"]["get"]["parameters"]:
        if parameter["name"] == "filter[tier]":
            parameter["description"] = "Filter by evidence tier (tier_one, tier_two)"


def _drop_nested_field(live: dict[str, Any]) -> None:
    # Reached only through ReleaseList.
    del live["components"]["schemas"]["ReleaseResponse"]["properties"]["version"]


def _drop_field_named_like_a_keyword(live: dict[str, Any]) -> None:
    schema = live["components"]["schemas"]["ReleaseResponse"]
    schema["properties"]["description"] = {"type": "string"}


def _require_new_parameter(live: dict[str, Any]) -> None:
    live["paths"]["/api/genes/"]["get"]["parameters"].append(
        {"name": "tenant", "in": "query", "required": True, "schema": {}}
    )


def _require_path_level_parameter(live: dict[str, Any]) -> None:
    live["paths"]["/api/genes/"]["parameters"] = [
        {"name": "X-Tenant", "in": "header", "required": True, "schema": {}}
    ]


def _require_login(live: dict[str, Any]) -> None:
    live["paths"]["/api/genes/"]["get"]["security"] = [{"HTTPBearer": []}]


def _require_login_everywhere(live: dict[str, Any]) -> None:
    live["security"] = [{"HTTPBearer": []}]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_require_new_parameter, "query tenant"),
        (_require_path_level_parameter, "header X-Tenant"),
        (_require_login, "HTTPBearer"),
        (_require_login_everywhere, "HTTPBearer"),
        (_remove_path, "GET /api/statistics/summary"),
        (_lower_page_size, "GET /api/genes/"),
        (_rename_tier, "tier_one"),
        (_drop_nested_field, "schema ReleaseResponse"),
        (_drop_field_named_like_a_keyword, "schema ReleaseResponse"),
    ],
)
def test_drift_fails_with_a_readable_diff(
    check: ModuleType,
    live: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: Any,
    expected: str,
) -> None:
    original = copy.deepcopy(live)
    change(live)
    assert live != original
    assert _run(check, live, tmp_path) == 1
    out = capsys.readouterr().out
    assert expected in out
    assert "--- snapshot:" in out and "+++ live:" in out


@pytest.mark.parametrize("content", ["", "<html>", "{}", "[]"])
def test_unreadable_document_is_an_error_not_a_pass(
    check: ModuleType, tmp_path: Path, content: str
) -> None:
    path = tmp_path / "openapi.json"
    path.write_text(content, encoding="utf-8")
    assert check.main([str(path)]) == 2
    assert check.main([str(tmp_path / "missing.json")]) == 2


def test_services_name_only_paths_the_check_covers(check: ModuleType) -> None:
    # A path spelled out in a service must not escape the contract and this check.
    for module in _SERVICES.glob("*.py"):
        code = re.sub(r'""".*?"""', "", module.read_text(encoding="utf-8"), flags=re.S)
        for path in re.findall(r"[\"'](/(?:api/|version)[^\"'?]*)", code):
            assert path in check._EXPOSED_PATHS, f"{module.name}: {path}"
