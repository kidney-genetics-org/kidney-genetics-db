"""Following the pagination contract to the end visits every record exactly once."""

from __future__ import annotations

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
            return {
                "data": self.rows[(page - 1) * size : page * size],
                "meta": {
                    "total": len(self.rows),
                    "page": page,
                    "per_page": size,
                    "page_count": -(-len(self.rows) // size),
                },
            }
        if path == "/api/curation/associations/":
            offset, limit = params.get("offset", 0), params["limit"]
            assert limit <= 1000
            return {
                "data": self.rows[offset : offset + limit],
                "meta": {"total": len(self.rows), "limit": limit, "offset": offset},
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
async def test_next_offset_reaches_every_partner_once(mode: str, limit: int) -> None:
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
        offset = out["meta"].get("next_offset")
    assert seen == [f"P{i:03d}" for i in range(300)]


@pytest.mark.parametrize("mode", MODES)
async def test_next_offset_reaches_every_curated_association_once(mode: str) -> None:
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
        offset = out["meta"].get("next_offset")
    assert seen == [f"G{i}" for i in range(2100) if i % 2]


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
