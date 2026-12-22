"""Curated-associations service: published gene-disease records (#437).

Reads the public ``/api/curation/associations/`` list (published records only).
A record approved by an AI agent is published before a person has reviewed it, so
every response mode says who approved it. The records never feed the KGDB evidence
score or tier.
"""

from __future__ import annotations

from typing import Any

from ..client.api_client import ApiClient
from ..contract import CURATION_ASSOCIATIONS
from .errors import invalid_input
from .resolve import symbol_for
from .shaping import apply_window

#: Largest page the API serves; longer lists are read page by page.
_API_PAGE_SIZE = 1000

_MINIMAL = (
    "gene_symbol",
    "disease_id",
    "disease_name",
    "relationship_type",
    "evidence_strength",
    "moi",
    "approval_kind",
    "human_reviewed_at",
)
_COMPACT = (
    *_MINIMAL,
    "moi_label",
    "methodology",
    "methodology_version",
    "source",
    "external_url",
    "published_at",
)
_STANDARD = (
    *_COMPACT,
    "evidence_summary",
    "external_curator",
    "external_reviewer",
    "scores",
)
_FIELDS = {"minimal": _MINIMAL, "compact": _COMPACT, "standard": _STANDARD}


async def list_curated_associations(
    client: ApiClient,
    *,
    gene_symbol: str | None,
    relationship_type: str | None,
    offset: int = 0,
    response_mode: str,
) -> dict[str, Any]:
    """Return published associations, optionally for one gene and relationship type.

    Args:
        client: Configured API client.
        gene_symbol: Approved symbol to filter on (server side), or ``None``.
        relationship_type: ``mendelian`` or ``susceptibility`` (filtered here),
            or ``None``.
        offset: Number of matching records to skip (the ``next.offset`` of the
            previous call).
        response_mode: ``full`` returns every field incl. citations and
            diagnostics.

    Returns:
        ``{"associations": [...], "total": int}``; ``total`` counts every match,
        not only the returned ones.

    Raises:
        McpToolError: ``invalid_input`` for a negative *offset* or an invalid
            *gene_symbol*.
    """
    if offset < 0:
        raise invalid_input("offset must be 0 or greater", field="offset")
    params: dict[str, Any] = {"limit": _API_PAGE_SIZE}
    resolved_from = None
    if gene_symbol:
        gene_symbol, resolved_from = await symbol_for(client, gene_symbol)
        params["gene_symbol"] = gene_symbol
    rows: list[Any] = []
    while True:
        payload: Any = await client.get(
            CURATION_ASSOCIATIONS, params={**params, "offset": len(rows)}
        )
        page = payload.get("data", []) if isinstance(payload, dict) else []
        rows.extend(page)
        if len(page) < _API_PAGE_SIZE:
            break
    rows = [
        r
        for r in rows
        if isinstance(r, dict)
        and (
            relationship_type is None or r.get("relationship_type") == relationship_type
        )
    ]
    fields = _FIELDS.get(response_mode)
    if fields is not None:
        rows = [{k: r.get(k) for k in fields} for r in rows]
    out: dict[str, Any] = {"associations": rows[offset:], "total": len(rows)}
    if resolved_from:
        out["resolved_from"] = resolved_from
    return apply_window(
        out,
        "associations",
        total=len(rows),
        mode=response_mode,
        arguments={
            "gene_symbol": gene_symbol,
            "relationship_type": relationship_type,
            "offset": offset,
        },
    )
