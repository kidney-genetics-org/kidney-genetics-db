"""Unexpected tool errors are logged to stderr without user data or secrets."""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any

import pytest

from kidney_genetics_mcp.services.dataclass import GENE
from kidney_genetics_mcp.services.errors import McpToolError
from kidney_genetics_mcp.services.safe_tool import run_tool

#: Stands for a caller's input; no source line below spells it out.
_USER_INPUT = "patient-query-4711"


def _buggy_parser(value: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise RuntimeError(f"cannot parse {value}") from exc


async def _fail() -> dict[str, Any]:
    return {"score": _buggy_parser(_USER_INPUT)}


async def test_unexpected_error_is_logged_with_its_stack(
    caplog: pytest.LogCaptureFixture,
) -> None:
    out = await run_tool(_fail, data_class=GENE, response_mode="compact")
    assert out["error_code"] == "internal"
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    message = record.getMessage()
    # Both exceptions of the chain, and the line that raised.
    assert "RuntimeError" in message and "ValueError" in message
    assert "_buggy_parser" in message and "gene tool" in message


async def test_log_and_envelope_carry_no_user_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    out = await run_tool(_fail, data_class=GENE, response_mode="compact")
    assert caplog.records
    assert _USER_INPUT not in caplog.text + str(out)


async def test_expected_tool_errors_are_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler() -> dict[str, Any]:
        raise McpToolError("not_found", "no such gene")

    await run_tool(handler, data_class=GENE, response_mode="compact")
    assert not caplog.records


@pytest.mark.parametrize("setup", ["", "configure_logging()"])
def test_log_goes_to_stderr_and_stdout_stays_clean(setup: str) -> None:
    code = f"""
import asyncio
from kidney_genetics_mcp.server import configure_logging
from kidney_genetics_mcp.services.safe_tool import run_tool
{setup}
async def fail():
    raise RuntimeError("boom")
asyncio.run(run_tool(fail, data_class="gene", response_mode="compact"))
"""
    result = subprocess.run(  # noqa: S603 — fixed arguments
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout == ""
    assert "Unexpected error in a gene tool: RuntimeError" in result.stderr
