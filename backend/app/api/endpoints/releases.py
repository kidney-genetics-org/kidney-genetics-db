"""
Data Release API endpoints

Provides endpoints for managing CalVer versioned data releases.
Supports creating releases, publishing immutable snapshots, and downloading exports.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import Integer, cast, func
from sqlalchemy.orm import Session

from app.api.deps import get_db, release_connection
from app.api.endpoints.auth import get_current_user, oauth2_scheme_optional
from app.core.dependencies import require_admin
from app.core.exceptions import GeneNotFoundError
from app.core.exceptions import ValidationError as DomainValidationError
from app.core.logging import get_logger
from app.models.data_release import DataRelease
from app.models.user import User
from app.schemas.releases import ReleaseList, ReleaseResponse, ReleaseUpdate
from app.services.release_service import (
    ReleasePublishError,
    ReleaseService,
    ReleaseSnapshotError,
    resolve_export_path,
)

logger = get_logger(__name__)
router = APIRouter()


async def _may_see_drafts(request: Request, db: Session = Depends(get_db)) -> bool:
    """Admins see unpublished releases; anyone else, only published ones.

    An expired token is a 401 as elsewhere, not an anonymous request: the client then refreshes
    it instead of showing an admin a list without drafts.
    """
    token = await oauth2_scheme_optional(request)
    return token is not None and (await get_current_user(token, db)).role == "admin"


@router.get("/", response_model=ReleaseList)
def list_releases(
    db: Session = Depends(get_db),
    may_see_drafts: bool = Depends(_may_see_drafts),
    status: str | None = Query(None, description="Filter by status (draft/published)"),
    limit: int = Query(100, ge=1, le=1000, description="Maximum results"),
    offset: int = Query(0, ge=0, description="Result offset"),
) -> dict[str, Any]:
    """
    List all data releases.

    Returns releases ordered by version (newest first).
    Optionally filter by status. Only admins see unpublished releases.
    """
    logger.sync_info("Listing releases", status=status, limit=limit, offset=offset)

    query = db.query(DataRelease)
    if not may_see_drafts:
        query = query.filter(DataRelease.status == "published")

    if status:
        query = query.filter(DataRelease.status == status)

    total = query.count()
    releases = (
        query.order_by(
            cast(func.split_part(DataRelease.version, ".", 1), Integer).desc(),
            cast(func.split_part(DataRelease.version, ".", 2), Integer).desc(),
        )
        .limit(limit)
        .offset(offset)
        .all()
    )
    release_connection(db)

    return {"data": releases, "meta": {"total": total, "limit": limit, "offset": offset}}


@router.get("/{version}", response_model=ReleaseResponse)
def get_release(
    version: str,
    db: Session = Depends(get_db),
    may_see_drafts: bool = Depends(_may_see_drafts),
) -> DataRelease:
    """
    Get release metadata by version.

    Args:
        version: CalVer version string (e.g., "2025.10")

    Returns:
        Release metadata including checksum and citation info

    Raises:
        404: Release not found, or not published and the caller is not an admin
    """
    logger.sync_info("Getting release", version=version)

    release: DataRelease | None = db.query(DataRelease).filter_by(version=version).first()
    release_connection(db)
    if not release or not (may_see_drafts or release.status == "published"):
        raise GeneNotFoundError(version)

    return release


@router.get("/{version}/genes")
async def get_release_genes(
    version: str,
    db: Session = Depends(get_db),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    may_see_drafts: bool = Depends(_may_see_drafts),
) -> dict[str, Any]:
    """
    Get genes from a specific release.

    Served from the release's immutable export snapshot, so results do not
    change as the live gene set evolves.

    Args:
        version: Release version
        limit: Maximum genes to return
        offset: Pagination offset

    Returns:
        Paginated list of genes from the release

    Raises:
        404: Release not found, or not published and the caller is not an admin
        422: Release not published
    """
    service = ReleaseService(db)

    try:
        result = await service.get_release_genes(version, limit, offset)
        return {
            "data": result,
            "meta": {
                "version": version,
                "total": result["total"],
                "limit": limit,
                "offset": offset,
            },
        }
    except ReleaseSnapshotError as e:
        # Server paths stay in the log, not the response
        await logger.error("Release snapshot unavailable", version=version, detail=str(e))
        raise HTTPException(status_code=500, detail="Release snapshot unavailable") from e
    except ValueError as e:
        if "not found" in str(e) or not may_see_drafts:
            raise GeneNotFoundError(version) from e
        else:
            raise DomainValidationError(reason=str(e)) from e


@router.get("/{version}/export")
def download_export(version: str, db: Session = Depends(get_db)) -> FileResponse:
    """
    Download JSON export file for a release.

    Args:
        version: Release version

    Returns:
        JSON file with release data

    Raises:
        404: Release not found or export file not available
    """
    logger.sync_info("Downloading export", version=version)

    release = db.query(DataRelease).filter_by(version=version).first()
    release_connection(db)
    if not release or release.status != "published":
        raise GeneNotFoundError(version)

    export_path = resolve_export_path(version, release.export_file_path)
    if export_path is None or not export_path.is_file():
        raise GeneNotFoundError(version)

    headers = {"X-Checksum-SHA256": release.export_checksum} if release.export_checksum else None
    return FileResponse(
        path=export_path,
        media_type="application/json",
        filename=f"kidney-genetics-db_{version}.json",
        headers=headers,
    )


@router.post("/", response_model=ReleaseResponse, dependencies=[Depends(require_admin)])
async def create_release(
    version: str = Query(..., description="CalVer version (e.g., 2025.10)"),
    release_notes: str = Query("", description="Optional release notes"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> DataRelease:
    """
    Create a draft release (admin only).

    Args:
        version: CalVer version string
        release_notes: Optional release notes
        current_user: Authenticated admin user

    Returns:
        Created draft release

    Raises:
        400: Version already exists
    """
    service = ReleaseService(db)

    try:
        release = await service.create_release(
            version=version, user_id=current_user.id, release_notes=release_notes
        )
        return release
    except ValueError as e:
        raise DomainValidationError(reason=str(e)) from e


@router.post(
    "/{release_id}/publish", response_model=ReleaseResponse, dependencies=[Depends(require_admin)]
)
async def publish_release(
    release_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_admin)
) -> DataRelease:
    """
    Publish a release (admin only).

    This operation:
    1. Exports current genes to an immutable JSON snapshot
    2. Calculates SHA256 checksum
    3. Mints a DOI, if Zenodo is configured
    4. Updates release record with metadata
    Live gene rows are left unchanged. The status is "publishing" meanwhile; a release left in
    that state by a crash can be published again after 30 minutes.

    Args:
        release_id: ID of release to publish
        current_user: Authenticated admin user

    Returns:
        Published release with export metadata

    Raises:
        404: Release not found
        409: Release is being published
        422: Release already published
        503: Publishing had to stop; the message says what to do
    """
    service = ReleaseService(db)

    try:
        release = await service.publish_release(release_id=release_id, user_id=current_user.id)
        return release
    except ReleasePublishError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ValueError as e:
        if "not found" in str(e):
            raise GeneNotFoundError(release_id) from e
        else:
            raise DomainValidationError(reason=str(e)) from e


@router.patch(
    "/{release_id}", response_model=ReleaseResponse, dependencies=[Depends(require_admin)]
)
async def update_release(
    release_id: int,
    update_data: ReleaseUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> DataRelease:
    """
    Update a draft release (admin only).

    Only draft releases can be updated. Published releases are immutable.

    Args:
        release_id: ID of release to update
        update_data: Fields to update (version and/or release_notes)
        current_user: Authenticated admin user

    Returns:
        Updated release

    Raises:
        404: Release not found
        409: Another request is changing the release
        422: Release is not an editable draft or version exists
    """
    service = ReleaseService(db)

    try:
        release = await service.update_release(
            release_id=release_id,
            version=update_data.version,
            release_notes=update_data.release_notes,
        )
        return release
    except ValueError as e:
        if "not found" in str(e):
            raise GeneNotFoundError(release_id) from e
        else:
            raise DomainValidationError(reason=str(e)) from e


@router.delete("/{release_id}", dependencies=[Depends(require_admin)])
async def delete_release(
    release_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_admin)
) -> dict[str, str]:
    """
    Delete a draft release (admin only).

    Only draft releases can be deleted. Published releases are immutable
    for data integrity and citation purposes.

    Args:
        release_id: ID of release to delete
        current_user: Authenticated admin user

    Returns:
        Success message

    Raises:
        404: Release not found
        409: Another request is changing the release
        422: Release is not a draft without a DOI
        503: The release may have a DOI; the message says what to do
    """
    service = ReleaseService(db)

    try:
        await service.delete_release(release_id=release_id)
        return {"message": f"Release {release_id} deleted successfully"}
    except ReleasePublishError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ValueError as e:
        if "not found" in str(e):
            raise GeneNotFoundError(release_id) from e
        else:
            raise DomainValidationError(reason=str(e)) from e
