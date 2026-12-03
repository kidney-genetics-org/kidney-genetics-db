"""ORCID format and ISO 7064 MOD 11-2 checksum validation."""

import re

ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")


def validate_orcid(value: str | None) -> str | None:
    """Validate an ORCID iD string (with ISO 7064 MOD 11-2 check digit)."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not ORCID_RE.match(cleaned):
        raise ValueError("ORCID must match 0000-0000-0000-000X")
    digits = cleaned.replace("-", "")
    total = 0
    for ch in digits[:-1]:
        total = (total + int(ch)) * 2
    remainder = total % 11
    result = (12 - remainder) % 11
    expected = "X" if result == 10 else str(result)
    if digits[-1] != expected:
        raise ValueError("ORCID check digit is invalid")
    return cleaned
