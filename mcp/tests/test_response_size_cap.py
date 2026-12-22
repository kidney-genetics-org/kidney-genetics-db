"""No tool result exceeds its budget or the hard cap, whatever the data look like."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from _envelope import unwrap
from fastmcp import Client

from kidney_genetics_mcp.client.api_client import ApiClient
from kidney_genetics_mcp.config import Settings, get_settings
from kidney_genetics_mcp.server import build_app
from kidney_genetics_mcp.services.annotations import get_gene_annotations
from kidney_genetics_mcp.services.dataclass import GENE
from kidney_genetics_mcp.services.errors import McpToolError
from kidney_genetics_mcp.services.evidence import get_gene_evidence
from kidney_genetics_mcp.services.safe_tool import run_tool
from kidney_genetics_mcp.services.shaping import CUT_MARK, MODES, apply_budget

_BASE = "http://test-backend"
_ANNOTATIONS = f"{_BASE}/api/annotations/genes/1/annotations"

_HUGE_LIST = [{"partner_symbol": f"GENE{i:05d}", "score": i} for i in range(20_000)]


def _size(value: Any) -> int:
    return len(json.dumps(value, default=str))


def _annotations(data: Any, **others: Any) -> dict[str, Any]:
    record = {"version": "12", "data": data, "metadata": {}, "updated_at": "2026-01-01"}
    return {
        "gene": {"id": 1, "symbol": "PKD1", "hgnc_id": "HGNC:9008"},
        "annotations": {"string_ppi": [record], **others},
    }


async def _get(payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    respx.get(_ANNOTATIONS).mock(return_value=httpx.Response(200, json=payload))
    client = ApiClient(base_url=_BASE)
    try:
        return await get_gene_annotations(client, 1, **kwargs)
    finally:
        await client.aclose()


@respx.mock
@pytest.mark.parametrize("mode", ["standard", "full"])
async def test_one_huge_record_stays_within_the_mode_budget(mode: str) -> None:
    out = await _get(
        _annotations({"ppi_score": 87.5, "interactions": _HUGE_LIST}),
        source="string_ppi",
        response_mode=mode,
    )
    dropped = out.pop("_dropped")
    budget = get_settings().mode_char_budgets[mode]
    assert budget * 0.9 < _size(out) <= budget

    data = out["annotations"]["string_ppi"][0]["data"]
    kept = len(data["interactions"])
    assert data["ppi_score"] == 87.5  # small fields survive
    assert data["interactions"] == _HUGE_LIST[:kept]
    assert dropped["cut"] == [
        {
            "path": "string_ppi[0].data.interactions",
            "unit": "items",
            "total": 20_000,
            "returned": kept,
        }
    ]
    assert "get_interaction_partners" in dropped["retrieve"]


@respx.mock
async def test_other_sources_survive_next_to_a_huge_record() -> None:
    hgnc = [{"version": "1", "data": {"symbol": "PKD1"}, "updated_at": "2026-01-01"}]
    out = await _get(
        _annotations({"interactions": _HUGE_LIST}, hgnc=hgnc), response_mode="standard"
    )
    assert out["annotations"]["hgnc"][0]["data"] == {"symbol": "PKD1"}
    assert "source=" in out["_dropped"]["retrieve"]


@pytest.mark.parametrize(
    "huge",
    [
        "x" * 500_000,
        "\u00e9\n" * 100_000,  # each character serializes to several
        {f"key{i}": i for i in range(50_000)},
        {f"key{i}": "v" * 5_000 for i in range(200)},
        [["nested"] * 100_000],
        {"a": {"b": {"c": {"d": list(range(100_000))}}}},
        {"k" * 100_000: 1, "ok": 2},
    ],
    ids=["text", "escaped", "keys", "wide", "list", "deep", "long-key"],
)
def test_any_shape_is_cut_to_the_budget_and_reported(huge: Any) -> None:
    payload = {"gene": "PKD1", "records": [{"id": 7, "data": huge}]}
    shaped, dropped = apply_budget(payload, 5_000, retrieve="ask again")
    assert _size(shaped) <= 5_000
    assert shaped["gene"] == "PKD1"
    assert shaped["records"][0]["id"] == 7
    assert dropped is not None
    assert 1 <= len(dropped["cut"]) <= 5
    assert all(len(c["path"]) <= 160 for c in dropped["cut"])
    assert all(c["returned"] < c["total"] for c in dropped["cut"])
    assert dropped["retrieve"] == "ask again"


def test_cut_text_is_marked_inline() -> None:
    shaped, _ = apply_budget({"summary": "polycystin " * 1000}, 500)
    assert shaped["summary"].startswith("polycystin polycystin")
    assert shaped["summary"].endswith(CUT_MARK)


@pytest.fixture
def small_cap(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    monkeypatch.setenv("KGDB_MCP_API_BASE_URL", _BASE)
    monkeypatch.setenv("KGDB_MCP_MAX_RESPONSE_CHARS_CAP", "16000")
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


@respx.mock
async def test_configured_cap_bounds_the_final_text_of_every_tool(
    small_cap: Settings,
) -> None:
    text = "t" * 30_000
    gene = {
        "id": "1",
        "attributes": {
            "approved_symbol": "PKD1",
            "sources": ["ClinGen"],
            "score_breakdown": {"note": text},
            "source_scores": {f"s{i}": text for i in range(9)},
        },
    }
    record = {"attributes": {"source_name": "HPO", "evidence_data": {"t": text}}}
    many = [{"source_name": f"s{i}", "display_name": "d" * 500} for i in range(200)]
    release = {"status": "published", "version": "2026.1", "citation_text": text}
    for path, body in {
        "/version": {"backend": {"version": "1.0.0"}},
        "/api/genes/resolve": {
            "data": None,
            "meta": {"candidates": [{"id": i, "name": "n" * 90} for i in range(999)]},
        },
        "/api/genes/": {"data": [gene] * 20, "meta": {"total": 20}},
        "/api/genes/PKD1": {"data": gene},
        "/api/genes/PKD1/evidence": {"data": [record] * 7, "meta": {}},
        "/api/annotations/genes/1/annotations": _annotations(
            {"interactions": _HUGE_LIST, "text": text}
        ),
        "/api/annotations/genes/1/annotations/summary": {"symbol": text},
        "/api/annotations/sources": many,
        "/api/datasources/": {"data": {"sources": []}},
        "/api/statistics/summary": {"data": {"overview": {"o": text}}},
        "/api/releases/": {"data": [release]},
        "/api/curation/associations/": {
            "data": [{"gene_symbol": "PKD1", "evidence_summary": text}] * 5
        },
    }.items():
        respx.get(f"{_BASE}{path}").mock(return_value=httpx.Response(200, json=body))

    calls: dict[str, dict[str, Any]] = {
        "get_capabilities": {},
        "resolve_gene": {"query": "x"},
        "search_genes": {},
        "get_gene": {"gene_symbol": "PKD1"},
        "get_gene_evidence": {"gene_symbol": "PKD1"},
        "get_gene_annotations": {"gene_id": 1},
        "get_constraint_summary": {"gene_id": 1},
        "get_interaction_partners": {"gene_id": 1, "min_string_score": 0},
        "get_database_stats": {},
        "list_sources": {},
        "get_release_citation": {},
        "list_curated_associations": {},
    }
    async with Client(build_app(small_cap)) as client:
        assert {t.name for t in await client.list_tools()} == set(calls)
        for name, arguments in calls.items():
            for mode in ["-"] if name == "get_capabilities" else MODES:
                extra = {} if mode == "-" else {"response_mode": mode}
                result = await client.call_tool(
                    name, {**arguments, **extra}, raise_on_error=False
                )
                text_size = len(result.content[0].text)
                assert text_size <= 16_000, (name, mode, text_size)
                frame = result.structured_content
                assert frame["unsafe_for_clinical_use"] is True
                if name == "get_capabilities":
                    assert "truncated" not in frame["result"]["meta"]
                elif name == "resolve_gene":
                    assert frame["error_code"] == "ambiguous_query"
                    assert frame["truncated"] is True and frame["choices"]


async def test_oversized_result_of_an_unbudgeted_tool_is_reported() -> None:
    async def handler() -> dict[str, Any]:
        return {"rows": [{"i": i, "t": "x" * 100} for i in range(5_000)]}

    out = unwrap(await run_tool(handler, data_class=GENE, response_mode="compact"))
    assert 0 < len(out["rows"]) < 5_000
    assert out["meta"]["truncated"] is True
    assert out["meta"]["dropped_summary"]["dropped_records"] == 5_000 - len(out["rows"])
    assert out["meta"]["effective_chars"] < 80_000


async def test_error_frames_are_capped_too() -> None:
    async def handler() -> dict[str, Any]:
        raise McpToolError("ambiguous_query", "many", choices=["c" * 100] * 5_000)

    out = await run_tool(handler, data_class=GENE, response_mode="compact")
    assert out["error_code"] == "ambiguous_query"
    assert _size(out) < 80_000
    assert out["choices"] and out["truncated"] is True


@respx.mock
async def test_omitted_evidence_sources_are_named() -> None:
    items = [
        {"attributes": {"source_name": f"S{i}", "evidence_data": {"t": "x" * 9000}}}
        for i in range(5)
    ]
    respx.get(f"{_BASE}/api/genes/PKD1/evidence").mock(
        return_value=httpx.Response(200, json={"data": items, "meta": {}})
    )
    client = ApiClient(base_url=_BASE)
    try:
        out = await get_gene_evidence(client, "PKD1", response_mode="standard")
        assert [r["source_name"] for r in out["evidence"]] == ["S0", "S1"]
        meta = out["_meta"]
        assert meta["evidence_returned"] == 2
        assert meta["evidence_omitted_sources"] == ["S2", "S3", "S4"]
        assert "sources=[" in meta["evidence_note"]
        rest = await get_gene_evidence(
            client, "PKD1", sources=["S2", "S3"], response_mode="standard"
        )
        assert [r["source_name"] for r in rest["evidence"]] == ["S2", "S3"]
        assert "_meta" not in rest
    finally:
        await client.aclose()
