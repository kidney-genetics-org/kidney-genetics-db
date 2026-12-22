"""Uniform tool execution wrapper: the GTS response envelope around a service.

Every tool returns the GeneFoundry response envelope v1.2: ``success``, the
service payload unchanged under ``result``, and ``_meta`` provenance
(``source``, ``data_version``, ``retrieved_at``). ``request_id``,
``elapsed_ms`` and ``unsafe_for_clinical_use`` are stamped by
:class:`~kidney_genetics_mcp.server.EnvelopeMiddleware`, which also sets MCP
``isError`` on a ``success: false`` frame.
"""

from __future__ import annotations

import json
import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..client.api_client import FETCH_TIMES
from ..config import get_settings
from ..contract import VERSION
from .errors import McpToolError
from .shaping import apply_budget, build_meta

if TYPE_CHECKING:
    from ..client.api_client import ApiClient

logger = logging.getLogger(__name__)

#: ``_meta.source``: the source database's short name (the namespace token).
SOURCE = "kgdb"


#: Room for what ``EnvelopeMiddleware`` stamps after the size check.
_STAMP_CHARS = 256
#: Room for the summary of a cut made by the size check itself.
_CUT_SUMMARY_CHARS = 1500


def _enforce_cap(envelope: dict[str, Any]) -> dict[str, Any]:
    """Cut an envelope that exceeds ``max_response_chars_cap``.

    Services already budget their large lists; this is the bound for every tool
    and for error frames (``choices``), whatever the data look like.

    Args:
        envelope: A complete success or error frame.

    Returns:
        The frame, at most the hard cap in size once it is stamped.
    """
    cap = get_settings().max_response_chars_cap - _STAMP_CHARS
    size = len(json.dumps(envelope, default=str))
    if size <= cap:
        return envelope
    if envelope["success"] is not True:
        frame, dropped = apply_budget(envelope, cap - _CUT_SUMMARY_CHARS)
        return {**frame, "truncated": True, "dropped_summary": dropped}
    body = {k: v for k, v in envelope["result"].items() if k != "meta"}
    fixed = size - len(json.dumps(body, default=str))
    body, dropped = apply_budget(
        body,
        cap - fixed - _CUT_SUMMARY_CHARS,
        retrieve="use a narrower response_mode or a filter of this tool",
    )
    meta = {
        **envelope["result"]["meta"],
        "effective_chars": len(json.dumps(body, default=str)),
        "dropped_summary": dropped,
        "truncated": True,
    }
    return {**envelope, "result": {**body, "meta": meta}}


def _stack(exc: BaseException) -> str:
    """Describe an exception chain by type and source line, without messages.

    A message can carry the caller's input, record data or a header value
    (``KeyError('...')``, ``float('...')``), so it stays out of the logs.

    Args:
        exc: The exception to describe.

    Returns:
        A multi-line description, outermost exception first.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = traceback.format_list(traceback.extract_tb(current.__traceback__))
        parts.append(f"{type(current).__name__}\n{''.join(frames)}".rstrip())
        current = current.__cause__ or current.__context__
    return "\ncaused by ".join(parts)


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _data_version(client: ApiClient) -> str:
    """The live API's version: the data are served live, not from a release."""
    try:
        body: Any = await client.get(VERSION)
        version = body["backend"]["version"]
    except Exception:  # noqa: BLE001 — provenance must not fail a good answer
        return "unknown"
    return str(version) if version else "unknown"


async def run_tool(
    coro_factory: Callable[[], Awaitable[dict[str, Any]]],
    *,
    data_class: str,
    response_mode: str,
    client: ApiClient | None = None,
) -> dict[str, Any]:
    """Execute a service handler and wrap it in the success or error envelope.

    Times the handler, attaches the ``data_class`` tag and a ``meta`` block to
    the payload, and consumes the internal ``_dropped``/``_meta`` channels a
    service may set:

    - ``_dropped`` — a ``dropped_summary`` from
      :func:`~kidney_genetics_mcp.services.shaping.apply_budget` (signals
      truncation).
    - ``_meta`` — extra meta fields to surface (sampling signals,
      ``applied_sort``, ``ignored_params``, …) so no server behavior stays
      silent.

    A :class:`~kidney_genetics_mcp.services.errors.McpToolError` is returned as
    its error frame. Any other (unexpected) exception is mapped to an
    ``internal`` frame so a bug never leaks a stack trace or internal route; the
    stack is logged instead.

    Args:
        coro_factory: A zero-arg callable returning the awaitable service
            handler (so timing wraps the actual work, not coroutine creation).
        data_class: The ``data_class`` tag for the payload.
        response_mode: The resolved response_mode echoed in ``meta``.
        client: The API client the handler reads through; it supplies the
            ``_meta`` provenance. ``None`` for a tool that returns no data.

    Returns:
        ``{"success": True, "result": payload, "_meta": {...}}`` or an error
        frame ``{"success": False, "error_code", "message", "retryable", ...}``.
    """
    start = time.monotonic()
    token = FETCH_TIMES.set([])
    try:
        result = await coro_factory()
        fetched = FETCH_TIMES.get() or []
    except McpToolError as exc:
        return _enforce_cap(exc.to_envelope())
    except Exception as exc:  # noqa: BLE001 — never leak an internal error to clients
        logger.error("Unexpected error in a %s tool: %s", data_class, _stack(exc))
        return McpToolError(
            "internal",
            "the request could not be completed",
        ).to_envelope()
    finally:
        FETCH_TIMES.reset(token)
    elapsed_ms = round((time.monotonic() - start) * 1000, 1)
    dropped = result.pop("_dropped", None)
    extra_meta = result.pop("_meta", None)
    # Attach data_class before measuring so effective_chars reflects the real
    # serialized payload (everything except the self-referential meta block).
    result["data_class"] = data_class
    effective_chars = len(json.dumps(result, default=str))
    meta = build_meta(
        mode=response_mode,
        effective_chars=effective_chars,
        dropped=dropped,
        extra=extra_meta,
    )
    meta["elapsed_ms"] = elapsed_ms
    result["meta"] = meta
    envelope_meta: dict[str, Any] = {"source": SOURCE}
    if client is not None:
        envelope_meta["data_version"] = await _data_version(client)
        envelope_meta["retrieved_at"] = _utc(min(fetched) if fetched else time.time())
    return _enforce_cap({"success": True, "result": result, "_meta": envelope_meta})
