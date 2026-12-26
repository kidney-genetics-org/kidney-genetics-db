"""
API dependencies
"""

from sqlalchemy.orm import Session
from starlette.requests import HTTPConnection

from app.core.database import get_db
from app.core.exceptions import ValidationError

__all__ = ["get_db", "reject_nul_bytes", "release_connection"]


def release_connection(db: Session) -> None:
    """Return the request's connection to the pool; call it once the queries of a thread job ran.

    Whatever follows in another thread (validating a sync handler's response, a cache write, the
    next query) waits for a free worker thread. Requests that wait while holding a connection,
    and threads that wait for one, block each other until the pool times out with a 503.

    Commits, but keeps loaded ORM objects usable: a plain commit expires them, and the next
    attribute access (say, response validation) would query again. A later query reconnects.
    """
    expire, db.expire_on_commit = db.expire_on_commit, False
    try:
        db.commit()
    finally:
        db.expire_on_commit = expire


async def reject_nul_bytes(connection: HTTPConnection) -> None:
    """422 for NUL characters in path or query values: PostgreSQL text cannot hold them."""
    if connection.scope["type"] != "http":
        return
    values = [*connection.path_params.items(), *connection.query_params.multi_items()]
    for name, value in values:
        if "\x00" in name or "\x00" in str(value):
            raise ValidationError(field=name.replace("\x00", ""), reason="NUL is not allowed")
