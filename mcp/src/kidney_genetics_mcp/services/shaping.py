"""Token-cost controls: response modes, field projection, sampling, budgets."""

from __future__ import annotations

import json
from typing import Any, Literal

from ..config import get_settings
from .errors import McpToolError

#: The ordered response-mode names (narrowest → widest).
MODES: tuple[str, ...] = ("minimal", "compact", "standard", "full")
DEFAULT_MODE = "compact"

#: Schema-visible enum for the ``response_mode`` parameter shared by every tool.
#: Typing a tool param with this ``Literal`` makes the four valid values appear
#: in the tool's JSON input schema (autocomplete + validation), instead of an
#: opaque ``string``. Kept in lockstep with :data:`MODES`.
ResponseMode = Literal["minimal", "compact", "standard", "full"]

#: Default cap for an inline list (interaction partners, source ids, …) shown
#: without an explicit opt-in, so a long list never blows the token budget the
#: rest of the server respects.
DEFAULT_SAMPLE_SIZE = 10

#: Characters of a response kept free for ``meta`` and the envelope when a mode
#: budget is limited by the hard cap.
META_RESERVE = 3000

#: Appended to a string that was cut, so a partial value never looks complete.
CUT_MARK = " [cut]"

#: Most cut positions listed in one response (the rest are counted).
_MAX_LISTED_CUTS = 5
#: Longest position reported for one cut (keys come from the data).
_MAX_CUT_PATH_CHARS = 160
#: Smallest share of the budget worth giving one entry of a large mapping.
_MIN_ENTRY_CHARS = 64


def char_budget(mode: str) -> int:
    """Return the character budget of a payload in *mode*, within the hard cap.

    Args:
        mode: The resolved response_mode.

    Returns:
        The mode budget, lowered if needed so payload plus ``meta`` stay under
        ``max_response_chars_cap``.
    """
    settings = get_settings()
    budget = settings.mode_char_budgets.get(mode, 12000)
    return min(budget, settings.max_response_chars_cap - META_RESERVE)


def resolve_mode(requested: str | None) -> str:
    """Validate/normalize a requested ``response_mode``.

    Args:
        requested: The response_mode string to validate, or ``None`` for the
            default.

    Returns:
        A validated response_mode string.

    Raises:
        McpToolError: With code ``invalid_input`` if *requested* is not one of
            :data:`MODES`.
    """
    if requested is None:
        return DEFAULT_MODE
    if requested not in MODES:
        raise McpToolError(
            "invalid_input",
            f"response_mode must be one of {MODES}",
            field="response_mode",
            allowed_values=list(MODES),
        )
    return requested


def project_fields(
    row: dict[str, Any],
    fields_by_mode: dict[str, tuple[str, ...]],
    mode: str,
) -> dict[str, Any]:
    """Project a record down to the fields allowed for *mode*.

    Each service supplies a ``fields_by_mode`` ladder where each mode lists the
    keys to keep (``minimal ⊊ compact ⊊ standard ⊊ full``). The conventional
    sentinel ``()`` (empty tuple) means "keep ALL fields" — used for ``full`` so
    nothing is dropped. Keys present in the ladder but absent from *row* are
    skipped (no ``KeyError``).

    Args:
        row: The full record to project.
        fields_by_mode: Mapping of mode name → tuple of keys to keep. An empty
            tuple keeps every field.
        mode: The resolved response_mode.

    Returns:
        A new dict containing only the projected keys (or a shallow copy of
        *row* when the ladder selects "all").
    """
    fields = fields_by_mode.get(mode)
    if fields is None or len(fields) == 0:
        return dict(row)
    return {key: row[key] for key in fields if key in row}


def sample_with_signal(
    items: list[Any],
    prefix: str,
    size: int = DEFAULT_SAMPLE_SIZE,
    retrieve: str = "the rest is not in this response",
) -> tuple[list[Any], dict[str, Any]]:
    """Down-sample an inline list to a bounded sample with a meta signal.

    When *items* exceeds *size*, return only the first *size* entries plus a
    machine-readable signal block — ``{prefix}_total`` / ``{prefix}_returned`` /
    ``{prefix}_truncated`` / ``{prefix}_note`` — that tells the agent the
    omission happened and how much was dropped. When the list already fits
    (``len(items) <= size``) it is returned whole with an EMPTY signal, so the
    caller never emits a spurious truncation flag.

    Args:
        items: The full list of items.
        prefix: The meta-key prefix (e.g. ``"partners"`` →
            ``partners_total``/``partners_returned``/``partners_truncated``/
            ``partners_note``).
        size: Maximum number of entries to keep (default
            :data:`DEFAULT_SAMPLE_SIZE`).
        retrieve: How to get the rest, naming only parameters the calling tool
            really has.

    Returns:
        ``(sampled, signal)`` — *sampled* is the (possibly shortened) list and
        *signal* is the meta dict to merge (empty when no truncation occurred).
    """
    total = len(items)
    if total <= size:
        return list(items), {}
    sampled = list(items[:size])
    return sampled, {
        f"{prefix}_total": total,
        f"{prefix}_returned": len(sampled),
        f"{prefix}_truncated": True,
        f"{prefix}_note": f"showing {len(sampled)} of {total}; {retrieve}",
    }


def _size(obj: Any) -> int:
    """Return the serialized character size of *obj*."""
    return len(json.dumps(obj, default=str))


#: Returned by :func:`_fit` for a value that has no room at all.
_NO_ROOM = object()


def _fit(value: Any, budget: int, path: str, cuts: list[dict[str, Any]]) -> Any:
    """Cut *value* until it serializes to at most *budget* characters.

    A string or list keeps its start. A mapping keeps every entry that fits an
    equal share of the room, so small fields survive and the largest ones are
    cut. Each cut is recorded in *cuts*.

    Args:
        value: The JSON-like value to cut.
        budget: Maximum serialized size of the returned value.
        path: Position of *value* in the payload (for the record of the cut).
        cuts: Collects ``{"path", "unit", "total", "returned"}`` records.

    Returns:
        The value, cut as needed, or :data:`_NO_ROOM` when nothing fits.
    """
    if _size(value) <= budget:
        return value

    def record(unit: str, total: int, returned: int) -> None:
        cuts.append(
            {
                "path": path[:_MAX_CUT_PATH_CHARS],
                "unit": unit,
                "total": total,
                "returned": returned,
            }
        )

    if isinstance(value, str) and budget >= _size(CUT_MARK):
        lo, hi = 0, len(value) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _size(value[:mid] + CUT_MARK) <= budget:
                lo = mid
            else:
                hi = mid - 1
        record("characters", len(value), lo)
        return value[:lo] + CUT_MARK

    if isinstance(value, list) and budget >= 2:
        room = budget - 2
        kept: list[Any] = []
        for item in value:
            room -= _size(item) + (2 if kept else 0)
            if room < 0:
                break
            kept.append(item)
        if not kept:
            first = _fit(value[0], budget - 2, f"{path}[0]", cuts)
            kept = [] if first is _NO_ROOM else [first]
        if len(kept) < len(value):
            record("items", len(value), len(kept))
        return kept

    if isinstance(value, dict) and budget >= 2:
        room = budget - 2
        entries = list(value.items())[: max(1, room // _MIN_ENTRY_CHARS)]
        fitted: dict[Any, Any] = {}
        # Smallest first: what a small entry leaves unused goes to the larger ones.
        entries.sort(key=lambda entry: _size(entry[1]))
        for left, (key, item) in zip(range(len(entries), 0, -1), entries, strict=True):
            # The key, ": " and the ", " before the next entry.
            overhead = _size(str(key)) + 4
            child_path = f"{path}.{key}" if path else str(key)
            child = _fit(item, room // left - overhead, child_path, cuts)
            if child is not _NO_ROOM:
                fitted[key] = child
                room -= _size(child) + overhead
        if len(fitted) < len(value):
            record("fields", len(value), len(fitted))
        return {key: fitted[key] for key in value if key in fitted}

    return _NO_ROOM


def apply_budget(
    payload: dict[str, Any],
    max_chars: int,
    keep_min: int = 1,
    retrieve: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Trim *payload* until it serializes to at most *max_chars*.

    First pops trailing items of the payload's list-valued keys, largest list
    first. Each list keeps at least *keep_min* items so a real match is never
    reduced to an empty list (the "never empty when a match exists" contract).
    If the remaining records are still too large, the records themselves are
    cut (:func:`_fit`), so one huge record is bounded too. When anything was cut
    a ``dropped_summary`` is returned for :func:`build_meta` to surface a
    ``truncated`` flag.

    Args:
        payload: The data dict to potentially trim.
        max_chars: Maximum allowed serialized character count.
        keep_min: Minimum number of items the first step retains in EACH trimmed
            list. Defaults to 1.
        retrieve: How to get what was cut, reported in the summary.

    Returns:
        ``(shaped_payload, dropped_summary)`` where *dropped_summary* is ``None``
        when no trimming was needed. It counts whole records as
        ``dropped_records`` and lists cuts inside a record under ``cut``.
    """
    if _size(payload) <= max_chars:
        return payload, None
    shaped: dict[str, Any] = dict(payload)
    list_keys = [k for k, v in shaped.items() if isinstance(v, list)]
    # Largest list first so a single big list is trimmed before small ones.
    list_keys.sort(key=lambda k: _size(shaped[k]), reverse=True)
    dropped = 0
    for key in list_keys:
        items = shaped[key]
        if len(items) > keep_min and _size(shaped) > max_chars:
            # Serialized size grows with the prefix length, so binary-search the
            # longest prefix that fits (never shorter than keep_min).
            lo, hi = keep_min, len(items) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                shaped[key] = items[:mid]
                if _size(shaped) <= max_chars:
                    lo = mid
                else:
                    hi = mid - 1
            shaped[key] = items[:lo]
            dropped += len(items) - lo
        if _size(shaped) <= max_chars:
            break
    summary: dict[str, Any] = {
        "dropped_records": dropped,
        "reason": "max_response_chars",
    }
    cuts: list[dict[str, Any]] = []
    fitted = _fit(shaped, max_chars, "", cuts)
    shaped = {} if fitted is _NO_ROOM else fitted
    if cuts:
        summary["cut"] = cuts[:_MAX_LISTED_CUTS]
        summary["cut_count"] = len(cuts)
    if retrieve:
        summary["retrieve"] = retrieve
    return shaped, summary


def apply_window(
    payload: dict[str, Any],
    key: str,
    *,
    total: int,
    mode: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Budget a payload whose *key* holds rows ``offset..`` of *total* ranked rows.

    What did not fit stays reachable: ``next`` in the signal holds the complete
    arguments of the next call. Its ``offset`` is the first row not returned,
    counted after the budget trimmed the list.

    Args:
        payload: The payload; ``payload[key]`` holds the rows from *offset* on.
        key: The list key, also the prefix of the meta signal.
        total: Length of the full list.
        mode: The resolved response_mode.
        arguments: The arguments of this call, its ``offset`` included; ``None``
            values are left out of ``next``.

    Returns:
        The payload with the ``_dropped`` / ``_meta`` channels of ``run_tool``.
    """
    shaped, dropped = apply_budget(payload, char_budget(mode))
    offset = arguments["offset"]
    end = offset + len(shaped[key])
    if dropped is not None:
        shaped["_dropped"] = dropped
    if end < total:
        shaped["_meta"] = {
            f"{key}_total": total,
            f"{key}_returned": end - offset,
            f"{key}_truncated": True,
            f"{key}_note": (
                f"showing {end - offset} of {total}; call the tool with the "
                "arguments in 'next' for the next ones"
            ),
            "next": {
                **{k: v for k, v in arguments.items() if v is not None},
                "offset": end,
                "response_mode": mode,
            },
        }
    return shaped


def build_meta(
    mode: str,
    effective_chars: int,
    dropped: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the ``meta`` block echoed in every payload.

    Args:
        mode: The resolved response_mode string.
        effective_chars: Number of characters in the shaped payload (data plus
            ``data_class``; the self-referential ``meta`` block is excluded).
        dropped: Optional ``dropped_summary`` from :func:`apply_budget`. When
            present a ``truncated`` flag is added.
        extra: Optional service-supplied meta fields merged verbatim (e.g.
            ``applied_sort``, ``ignored_params``, sampling signals). ``None``
            values are dropped.

    Returns:
        A meta dict with ``response_mode``, ``effective_chars``, optional
        ``dropped_summary``/``truncated``, and any merged *extra* fields.
    """
    meta: dict[str, Any] = {
        "response_mode": mode,
        "effective_chars": effective_chars,
    }
    if extra:
        for key, value in extra.items():
            if value is not None:
                meta[key] = value
    if dropped:
        meta["dropped_summary"] = dropped
        meta["truncated"] = True
    return meta
