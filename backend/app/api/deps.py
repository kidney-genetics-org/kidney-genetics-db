"""
API dependencies
"""

from fastapi import Request

from app.core.database import get_db
from app.core.exceptions import ValidationError

__all__ = ["get_db", "reject_nul_bytes"]


async def reject_nul_bytes(request: Request) -> None:
    """422 for NUL characters in path or query values: PostgreSQL text cannot hold them."""
    values = [*request.path_params.items(), *request.query_params.multi_items()]
    for name, value in values:
        if "\x00" in name or "\x00" in str(value):
            raise ValidationError(field=name.replace("\x00", ""), reason="NUL is not allowed")
