#!/usr/bin/env python3
"""Compare the committed OpenAPI snapshot with a live backend's OpenAPI document.

``make contract-verify`` proves that the generated modules match the snapshot, not
that the snapshot matches the backend. This check does the latter, limited to what
the MCP consumes: for each exposed path the security requirement, the parameters
(path-level ones included), the success response and every component schema
reachable from it. A new optional parameter is not drift. Wording (titles,
summaries, descriptions) is ignored, except the evidence tier and group
vocabularies, which the API documents only in a parameter description.

Limit: most consumed endpoints, the gene and annotation ones among them, declare
their response only as an object with ``additionalProperties: true``. A field that
such a response loses or renames is not in the OpenAPI document, so this check
cannot see it.

Exit status: 0 when equal, 1 on drift (with a unified diff on stdout), 2 when the
document cannot be read.

Usage::

    uv run python scripts/check_live_contract.py /path/to/openapi.json
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gen_contract import _EXPOSED_PATHS, _SNAPSHOT, _extract_described_enum

#: Keywords that never change what a client sends or receives. They are dropped
#: only where they are schema keywords: a *property* may have any of these names.
_PROSE = frozenset(
    {"title", "description", "summary", "example", "examples", "deprecated"}
)
#: Keywords whose value maps free names to schemas.
_NAME_MAPS = frozenset({"properties", "patternProperties", "$defs"})
_REF_PREFIX = "#/components/schemas/"


def _strip_prose(schema: Any) -> Any:
    """Return *schema* without wording, keeping properties named like it."""
    if isinstance(schema, list):
        return [_strip_prose(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _NAME_MAPS and isinstance(value, dict):
            out[key] = {name: _strip_prose(child) for name, child in value.items()}
        elif key in ("enum", "const", "default"):
            out[key] = value
        elif key == "required" and isinstance(value, list):
            out[key] = sorted(value)
        elif key not in _PROSE:
            out[key] = _strip_prose(value)
    return out


def _refs(node: Any) -> set[str]:
    """Return the names of the component schemas *node* refers to directly."""
    if isinstance(node, list):
        return {name for item in node for name in _refs(item)}
    if not isinstance(node, dict):
        return set()
    found = {name for value in node.values() for name in _refs(value)}
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith(_REF_PREFIX):
        found.add(ref.removeprefix(_REF_PREFIX))
    return found


def _parameter(raw: dict[str, Any]) -> dict[str, Any]:
    """Return the part of a parameter that binds a client."""
    out: dict[str, Any] = {
        "required": raw.get("required", False),
        "schema": _strip_prose(raw.get("schema", {})),
    }
    if raw.get("name") in ("filter[tier]", "filter[group]"):
        out["documented_values"] = _extract_described_enum(raw.get("description"))
    return out


def _parameters(
    item: dict[str, Any], known: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """Return the parameters of a path's GET operation by location and name.

    Args:
        item: The OpenAPI path item.
        known: The parameters of the snapshot; an optional one missing there is
            left out. ``None`` keeps all.
    """
    # The operation's own definition overrides the path-level one.
    declared = [*item.get("parameters", []), *item["get"].get("parameters", [])]
    found = {f"{raw.get('in')} {raw.get('name')}": _parameter(raw) for raw in declared}
    return {
        name: parameter
        for name, parameter in found.items()
        if known is None or name in known or parameter["required"]
    }


def consumed_contract(
    spec: dict[str, Any], snapshot: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Reduce an OpenAPI document to the part the MCP consumes.

    Args:
        spec: A parsed OpenAPI document.
        snapshot: The reduced snapshot, when *spec* is compared with it: optional
            parameters it does not have are left out.

    Returns:
        ``{"paths": ..., "schemas": ...}``; a missing path or schema is ``None``.
    """
    paths: dict[str, Any] = {}
    for path in _EXPOSED_PATHS:
        item = spec.get("paths", {}).get(path, {})
        operation = item.get("get")
        known = snapshot["paths"][path] if snapshot else None
        if operation is None:
            paths[path] = None
            continue
        content = operation.get("responses", {}).get("200", {}).get("content", {})
        paths[path] = {
            "security": operation.get("security", spec.get("security", [])),
            "parameters": _parameters(item, known and known["parameters"]),
            "response": _strip_prose(
                content.get("application/json", {}).get("schema", {})
            ),
        }

    components = spec.get("components", {}).get("schemas", {})
    schemas: dict[str, Any] = {}
    pending = _refs(paths)
    while pending:
        name = pending.pop()
        schema = _strip_prose(components[name]) if name in components else None
        schemas[name] = schema
        pending |= _refs(schema) - schemas.keys()
    return {"paths": paths, "schemas": schemas}


def contract_diff(snapshot: dict[str, Any], live: dict[str, Any]) -> list[str]:
    """Return a readable diff of what the MCP consumes, empty when equal.

    Args:
        snapshot: The committed OpenAPI document.
        live: The live backend's OpenAPI document.

    Returns:
        Unified diff lines, one section per path or schema that differs.
    """
    before = consumed_contract(snapshot)
    after = consumed_contract(live, before)
    lines: list[str] = []
    for section, label in (("paths", "GET "), ("schemas", "schema ")):
        for name in sorted(before[section].keys() | after[section].keys()):
            texts = [
                json.dumps(side[section].get(name), indent=2, sort_keys=True)
                for side in (before, after)
            ]
            if texts[0] != texts[1]:
                lines += difflib.unified_diff(
                    texts[0].splitlines(),
                    texts[1].splitlines(),
                    f"snapshot: {label}{name}",
                    f"live: {label}{name}",
                    lineterm="",
                    n=4,
                )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check and return the process exit status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("openapi", type=Path, help="OpenAPI JSON of a live backend")
    args = parser.parse_args(argv)
    try:
        live = json.loads(args.openapi.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read {args.openapi}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(live, dict) or not live.get("paths"):
        print(f"{args.openapi} is not an OpenAPI document", file=sys.stderr)
        return 2

    snapshot = json.loads(_SNAPSHOT.read_text(encoding="utf-8"))
    diff = contract_diff(snapshot, live)
    if not diff:
        print(f"Live API matches the snapshot on {len(_EXPOSED_PATHS)} consumed paths.")
        return 0
    print("\n".join(diff))
    print(
        "\nThe live API differs from contract/openapi.snapshot.json in what the MCP "
        "consumes.\nIf the change is intended, update the snapshot, run "
        "`make -C mcp contract` and adapt the tools.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
