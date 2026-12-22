"""Every setting offered in .env.example must be one that Settings accepts."""

import re
from pathlib import Path

from app.core.config import Settings

EXAMPLE = Path(__file__).parents[1] / ".env.example"


def test_uncommenting_any_example_line_does_not_stop_startup():
    offered = set(re.findall(r"^#? ?([A-Z][A-Z0-9_]*)=", EXAMPLE.read_text(), re.M))
    assert "NCBI_API_KEY" in offered
    # KG_* overrides are read by the YAML settings, not by Settings
    assert {k for k in offered if not k.startswith("KG_")} <= set(Settings.model_fields)
