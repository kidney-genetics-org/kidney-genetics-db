"""Following the pagination contract to the end visits every record exactly once."""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from _envelope import unwrap
from fastmcp import FastMCP

from kidney_genetics_mcp.config import get_settings
from kidney_genetics_mcp.services.shaping import MODES
from kidney_genetics_mcp.tools.annotations import register as register_annotations
from kidney_genetics_mcp.tools.curation import register as register_curation
from kidney_genetics_mcp.tools.genes import register as register_genes

_SOURCES = [
    "ClinGen",
    "DiagnosticPanels",
    "GenCC",
    "HPO",
    "Literature",
    "PanelApp",
    "PubTator",
]


def _gene(i: int, symbol: str) -> dict[str, Any]:
    return {
        "type": "genes",
        "id": str(100_000 + i),
        "attributes": {
            "hgnc_id": f"HGNC:{10_000 + i}",
            "approved_symbol": symbol,
            "evidence_score": 87.35294117647058,
            "evidence_tier": "comprehensive_support",
            "evidence_group": "emerging_evidence",
            "sources": _SOURCES,
        },
    }


class _Backend:
    """In-memory API with the real endpoints' paging rules."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.requests = 0

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.requests += 1
        params = params or {}
        if path == "/version":
            return {"backend": {"version": "1.0.0"}}
        if path == "/api/genes/":
            size, page = params["page[size]"], params["page[number]"]
            assert 1 <= size <= 100
            tier = params.get("filter[tier]")
            rows = [
                row
                for row in self.rows
                if tier in (None, row["attributes"]["evidence_tier"])
            ]
            if params.get("sort") == "-symbol":
                rows.reverse()
            return {
                "data": rows[(page - 1) * size : page * size],
                "meta": {
                    "total": len(rows),
                    "page": page,
                    "per_page": size,
                    "page_count": -(-len(rows) // size),
                },
            }
        if path == "/api/curation/associations/":
            offset, limit = params.get("offset", 0), params["limit"]
            assert limit <= 1000
            symbol = params.get("gene_symbol")
            rows = [r for r in self.rows if symbol in (None, r["gene_symbol"])]
            return {
                "data": rows[offset : offset + limit],
                "meta": {"total": len(rows), "limit": limit, "offset": offset},
            }
        return {
            "gene": {"id": 1, "symbol": "PKD1"},
            "annotations": {"string_ppi": [{"data": {"interactions": self.rows}}]},
        }


async def _tool(register: Any, name: str, rows: list[dict[str, Any]]) -> Any:
    mcp = FastMCP("test")
    register(mcp, _Backend(rows))
    return await mcp.get_tool(name)


@pytest.mark.parametrize("mode", MODES)
async def test_every_page_size_reaches_every_gene_once(mode: str) -> None:
    symbols = [f"GENE{i:05d}-LONG{i:04d}"[:17] for i in range(150)]
    rows = [_gene(i, s) for i, s in enumerate(symbols)]
    tool = await _tool(register_genes, "search_genes", rows)
    budget = get_settings().mode_char_budgets[mode]
    for page_size in range(1, 101):
        seen: list[str] = []
        page = 1
        while True:  # a client that only counts pages up
            out = unwrap(
                await tool.fn(page=page, page_size=page_size, response_mode=mode)
            )
            seen += [g["approved_symbol"] for g in out["genes"]]
            assert "truncated" not in out["meta"]
            assert out["meta"]["effective_chars"] <= budget
            if not out["pagination"]["has_more"]:
                break
            page += 1
        assert seen == symbols, page_size


async def test_next_arguments_and_lowered_page_size_are_reported() -> None:
    rows = [_gene(i, f"G{i}") for i in range(90)]
    tool = await _tool(register_genes, "search_genes", rows)
    seen: list[str] = []
    arguments: dict[str, Any] | None = {"page_size": 100, "response_mode": "minimal"}
    while arguments:
        out = unwrap(await tool.fn(**arguments))
        seen += [g["approved_symbol"] for g in out["genes"]]
        assert len(out["genes"]) <= out["pagination"]["page_size"] < 100
        if arguments["page_size"] == 100:
            assert out["meta"]["page_size_requested"] == 100
            assert "limited to" in out["meta"]["page_size_note"]
        arguments = out["pagination"].get("next")
    assert seen == [f"G{i}" for i in range(90)]


async def test_unusually_wide_hits_are_never_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Symbols at the database column width, with the lowest hard cap allowed.
    monkeypatch.setenv("KGDB_MCP_MAX_RESPONSE_CHARS_CAP", "16000")
    get_settings.cache_clear()
    try:
        symbols = [f"{i:03d}".ljust(100, "X") for i in range(120)]
        rows = [_gene(i, s) for i, s in enumerate(symbols)]
        tool = await _tool(register_genes, "search_genes", rows)
        for mode in MODES:
            seen: list[str] = []
            page = 1
            while True:
                out = unwrap(
                    await tool.fn(page=page, page_size=100, response_mode=mode)
                )
                seen += [g["approved_symbol"] for g in out["genes"]]
                assert "truncated" not in out["meta"]
                if not out["pagination"]["has_more"]:
                    break
                page += 1
            assert seen == symbols
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("limit", [1, 25, 1000])
async def test_offset_paging_reaches_every_partner_once(mode: str, limit: int) -> None:
    rows = [
        {
            "partner_symbol": f"P{i:03d}",
            "string_score": 1000 - i,
            "partner_evidence": 50,
            "weighted_score": 1.5,
        }
        for i in range(300)
    ]
    tool = await _tool(register_annotations, "get_interaction_partners", rows)
    seen: list[str] = []
    offset: int | None = 0
    while offset is not None:
        out = unwrap(
            await tool.fn(gene_id=1, limit=limit, offset=offset, response_mode=mode)
        )
        seen += [p["partner_symbol"] for p in out["partners"]]
        if "partners_returned" in out["meta"]:
            assert out["meta"]["partners_returned"] == len(out["partners"])
        offset = out["meta"].get("next", {}).get("offset")
    assert seen == [f"P{i:03d}" for i in range(300)]


@pytest.mark.parametrize("mode", MODES)
async def test_offset_paging_reaches_every_curated_association_once(mode: str) -> None:
    # More than one API page (1000), half of them filtered out here.
    rows = [
        {
            "id": i,
            "gene_symbol": f"G{i}",
            "disease_name": "polycystic kidney disease " * 4,
            "relationship_type": "mendelian" if i % 2 else "susceptibility",
        }
        for i in range(2100)
    ]
    tool = await _tool(register_curation, "list_curated_associations", rows)
    seen: list[str] = []
    offset: int | None = 0
    while offset is not None:
        out = unwrap(
            await tool.fn(
                relationship_type="mendelian", offset=offset, response_mode=mode
            )
        )
        assert out["total"] == 1050
        seen += [a["gene_symbol"] for a in out["associations"]]
        offset = out["meta"].get("next", {}).get("offset")
    assert seen == [f"G{i}" for i in range(2100) if i % 2]


async def _follow_next(tool: Any, arguments: dict[str, Any], key: str) -> list[Any]:
    """Collect every row using only the ``next`` arguments after the first call."""
    seen: list[Any] = []
    following: dict[str, Any] | None = arguments
    while following is not None:
        out = unwrap(await tool.fn(**following))
        seen += out[key]
        following = (out["pagination"] if key == "genes" else out["meta"]).get("next")
    return seen


async def test_next_alone_continues_a_filtered_and_sorted_search() -> None:
    rows = [_gene(i, f"G{i:03d}") for i in range(200)]
    for i, row in enumerate(rows):
        row["attributes"]["evidence_tier"] = (
            "comprehensive_support" if i % 4 == 0 else "minimal_evidence"
        )
    tool = await _tool(register_genes, "search_genes", rows)
    seen = await _follow_next(
        tool,
        {"tier": "comprehensive_support", "sort": "-symbol", "page_size": 7},
        "genes",
    )
    expected = [f"G{i:03d}" for i in range(0, 200, 4)][::-1]
    assert [g["approved_symbol"] for g in seen] == expected


async def test_next_repeats_every_argument_of_the_search() -> None:
    tool = await _tool(
        register_genes, "search_genes", [_gene(i, f"G{i}") for i in range(9)]
    )
    arguments = {
        "query": "G",
        "tier": "comprehensive_support",
        "group": "emerging_evidence",
        "min_score": 0.0,
        "max_score": 100.0,
        "min_count": 0,
        "max_count": 7,
        "source": "HPO",
        "sort": "-evidence_score",
        "page_size": 2,
        "response_mode": "standard",
    }
    assert arguments.keys() | {"page"} == inspect.signature(tool.fn).parameters.keys()
    out = unwrap(await tool.fn(**arguments))
    assert out["pagination"]["next"] == {**arguments, "page": 2}


async def test_long_query_repeated_in_next_does_not_cost_hits() -> None:
    rows = [_gene(i, f"G{i:03d}") for i in range(60)]
    tool = await _tool(register_genes, "search_genes", rows)
    query = "\u00e9" * 200  # the longest allowed; six characters each in JSON
    seen = await _follow_next(tool, {"query": query, "page_size": 50}, "genes")
    assert [g["approved_symbol"] for g in seen] == [f"G{i:03d}" for i in range(60)]
    out = unwrap(await tool.fn(query=query, page_size=50))
    assert out["meta"]["effective_chars"] <= get_settings().mode_char_budgets["compact"]


async def test_next_alone_continues_the_offset_tools() -> None:
    partners = [
        {"partner_symbol": f"P{i:03d}", "string_score": 1000 - i} for i in range(300)
    ]
    tool = await _tool(register_annotations, "get_interaction_partners", partners)
    seen = await _follow_next(
        tool,
        {
            "gene_id": 1,
            "min_string_score": 900,
            "limit": 40,
            "response_mode": "minimal",
        },
        "partners",
    )
    assert [p["partner_symbol"] for p in seen] == [f"P{i:03d}" for i in range(101)]

    records = [
        {
            "gene_symbol": "PKD1" if i % 3 else "UMOD",
            "disease_id": f"D{i}",
            "disease_name": "polycystic kidney disease " * 9,
            "relationship_type": "mendelian" if i % 2 else "susceptibility",
        }
        for i in range(240)
    ]
    tool = await _tool(register_curation, "list_curated_associations", records)
    seen = await _follow_next(
        tool, {"gene_symbol": "PKD1", "relationship_type": "mendelian"}, "associations"
    )
    assert [a["disease_id"] for a in seen] == [
        f"D{i}" for i in range(240) if i % 2 and i % 3
    ]


@pytest.mark.parametrize(
    ("register", "name", "arguments"),
    [
        (register_annotations, "get_interaction_partners", {"gene_id": 1}),
        (register_curation, "list_curated_associations", {}),
    ],
)
async def test_negative_offset_is_invalid_input(
    register: Any, name: str, arguments: dict[str, Any]
) -> None:
    tool = await _tool(register, name, [])
    envelope = await tool.fn(offset=-1, **arguments)
    assert envelope["error_code"] == "invalid_input"
    assert envelope["field"] == "offset"
