"""
Version information endpoint - Public access, no auth required

This endpoint provides version information for all system components:
- Backend API version (from pyproject.toml)
- Database schema revision (from Alembic's alembic_version table)
- Frontend version (added by frontend when querying)
- Environment information
"""

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_db, release_connection
from app.core.logging import get_logger
from app.core.version import get_all_versions

router = APIRouter()
logger = get_logger(__name__)


@router.get("/version")
def get_version(db: Session = Depends(get_db)) -> dict[str, Any]:
    """
    Get version information for all components.

    Public endpoint - no authentication required.

    Returns:
        Dict containing version information for backend, database, and environment:
        {
            "backend": {
                "version": "0.1.0",
                "name": "kidney-genetics-db",
                "type": "FastAPI"
            },
            "database": {
                "version": "0012",
                "alembic_revision": "0012"
            },
            "environment": "production",
            "timestamp": "2025-10-10T14:30:00Z"
        }
    """
    logger.sync_info("Version information requested")

    versions = get_all_versions(db)
    release_connection(db)

    logger.sync_debug(
        "Version info returned",
        backend_version=versions["backend"]["version"],
        database_version=versions["database"].get("version", "unknown"),
        environment=versions.get("environment", "unknown"),
    )

    return versions
