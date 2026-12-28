.PHONY: install check contract contract-verify contract-check-live run

# Install runtime + dev dependencies.
install:
	uv sync --locked --group dev

# Full local gate: lint (ruff), type-check (mypy strict), tests (pytest).
# Generated contract artifacts are excluded from ruff + mypy via pyproject.
check:
	uv run ruff check . && uv run mypy src/ && uv run pytest

# Regenerate the API contract package from the committed OpenAPI snapshot.
# Emits _generated_paths.py, _generated_enums.py, and _generated_models.py.
contract:
	uv run python scripts/gen_contract.py

# CI-only: fail if committed contract artifacts are stale. Separate from
# `check` so local runs do not regenerate tracked artifacts.
contract-verify:
	uv run python scripts/gen_contract.py --check

# Fail if a live backend's OpenAPI document differs from the committed snapshot in
# a path or schema the MCP consumes. A relative OPENAPI is resolved from mcp/,
# because `make -C mcp` changes into it: pass an absolute path from elsewhere.
contract-check-live:
	@test -n "$(OPENAPI)" || { echo "usage: make -C mcp contract-check-live OPENAPI=/path/to/openapi.json" >&2; exit 2; }
	uv run python scripts/check_live_contract.py "$(OPENAPI)"

# Run the MCP server (streamable-HTTP on KGDB_MCP_PORT, default 8789).
run:
	uv run kidney-genetics-mcp
