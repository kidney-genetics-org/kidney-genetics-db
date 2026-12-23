"""
Release Service for CalVer data releases

Handles creating and publishing versioned, immutable JSON data snapshots.
"""

import asyncio
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import SessionLocal, get_thread_pool_executor
from app.core.exceptions import ResourceConflictError
from app.core.logging import get_logger
from app.db.safe_sql import refresh_score_views
from app.models.data_release import DataRelease
from app.models.gene_disease_association import GeneNoAssociationAssessment as Assessment
from app.schemas.gene_disease_association import AssociationResponse, NoAssociationResponse
from app.services import gene_disease_association_service as gda_service
from app.services.zenodo_service import MintOutcomeUnknownError, ZenodoService

logger = get_logger(__name__)


GENE_ID_FIELDS = ("approved_symbol", "hgnc_id", "aliases")
_sidecar_lock = threading.Lock()
# (export, checksum) -> the state of the file that failed, and until when to believe it
_failed_snapshots: dict[tuple[str, str | None], tuple[tuple[int, ...] | None, float]] = {}
_FAILED_SNAPSHOT_SECONDS = 300


class ReleaseSnapshotError(Exception):
    """A published release's export snapshot is missing or does not match its checksum."""


class ReleasePublishError(Exception):
    """Publishing stopped, and the release is a draft again; the message is for the admin."""


# A publish attempt is cut off after the timeout, so one older than the lease has crashed and
# another may take its place.
PUBLISH_TIMEOUT = timedelta(minutes=25)
PUBLISH_LEASE = timedelta(minutes=30)
# Zenodo may still finish a publish request that it did not answer
ZENODO_SETTLE_TIME = timedelta(minutes=15)


# Release columns that describe its export
SNAPSHOT_COLUMNS = (
    "published_at",
    "export_file_path",
    "export_checksum",
    "gene_count",
    "association_count",
    "no_association_count",
)


def _export_file_name(version: str) -> str:
    return f"kidney-genetics-db_{version}.json"


def resolve_export_path(version: str, stored_path: str | None) -> Path | None:
    """Where a release's export file is now.

    Older releases stored a path relative to the working directory, or their file may have moved
    to another EXPORT_DIR. Only a file with the name this release's export has is ever returned.
    """
    if not stored_path or Path(stored_path).name != _export_file_name(version):
        return None
    moved = Path(settings.EXPORT_DIR) / _export_file_name(version)
    stored = Path(stored_path)
    return moved if not stored.is_file() and moved.is_file() else stored


def _sidecar_path(export_path: str | Path) -> Path:
    """Small identifiers-only file served by the release genes endpoint."""
    return Path(export_path).with_suffix(".genes.json")


def _write_json(
    path: Path, data: Any, abandoned: threading.Event | None = None, indent: int | None = None
) -> None:
    """Write a file that others see complete or not at all, and not once ``abandoned`` is set."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)  # mkstemp's 0600 would shut out jobs that copy the exports
        if abandoned is not None and abandoned.is_set():
            raise RuntimeError(f"{path.name} belongs to a cancelled publish attempt")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_sidecar(
    export_path: str | Path,
    genes: Iterable[dict[str, Any]],
    abandoned: threading.Event | None = None,
) -> None:
    ids = [{k: g[k] for k in GENE_ID_FIELDS} for g in genes]
    _write_json(_sidecar_path(export_path), ids, abandoned)


def _iter_export_genes(export_path: str | Path) -> Iterator[dict[str, Any]]:
    """Stream gene objects from a full export without loading the whole file."""
    decoder = json.JSONDecoder()
    marker = '"genes": ['
    with open(export_path, encoding="utf-8") as f:
        buf = ""
        while marker not in buf:
            chunk = f.read(1 << 16)
            if not chunk:
                raise ValueError("export has no genes array")
            buf += chunk
        buf = buf[buf.index(marker) + len(marker) :]
        while True:
            buf = buf.lstrip(" \t\r\n,")
            if buf.startswith("]"):
                return
            try:
                gene, end = decoder.raw_decode(buf)
            except json.JSONDecodeError:
                chunk = f.read(1 << 20)
                if not chunk:
                    raise
                buf += chunk
                continue
            yield gene
            buf = buf[end:]


@lru_cache(maxsize=8)
def _read_sidecar(sidecar: Path) -> tuple[dict[str, Any], ...]:
    with open(sidecar, encoding="utf-8") as f:
        genes = json.load(f)
    if not isinstance(genes, list):
        raise ValueError("sidecar is not a gene list")
    return tuple(genes)


def _file_state(path: str) -> tuple[int, ...] | None:
    """Changes whenever the file is replaced, repaired or made readable; None if missing."""
    try:
        s = os.stat(path)
    except OSError:
        return None
    return (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _load_release_genes(export_path: str, checksum: str | None) -> tuple[dict[str, Any], ...]:
    """Release gene identifiers, served from the sidecar.

    Releases published before the sidecar existed get it built once from the
    verified export (chunked checksum, streamed parse); the export is never
    modified. A failure is remembered for a few minutes, or until the export changes, so
    that bad snapshots are not re-read per request.
    """
    sidecar = _sidecar_path(export_path)
    if not sidecar.exists():
        with _sidecar_lock:
            failure_key = (export_path, checksum)
            state = _file_state(export_path)
            failed_state, until = _failed_snapshots.pop(failure_key, (None, 0.0))
            if state == failed_state and time.monotonic() < until:
                _failed_snapshots[failure_key] = (failed_state, until)
                raise ReleaseSnapshotError(export_path)
            if not sidecar.exists():
                try:
                    if checksum and ReleaseService._calculate_checksum(export_path) != checksum:
                        raise ReleaseSnapshotError(f"checksum mismatch: {export_path}")
                    _write_sidecar(export_path, _iter_export_genes(export_path))
                except (OSError, ValueError, KeyError, ReleaseSnapshotError) as e:
                    until = time.monotonic() + _FAILED_SNAPSHOT_SECONDS
                    _failed_snapshots[failure_key] = (state, until)
                    if isinstance(e, ReleaseSnapshotError):
                        raise
                    raise ReleaseSnapshotError(export_path) from e
    try:
        return _read_sidecar(sidecar)
    except (OSError, ValueError) as e:  # includes json.JSONDecodeError
        raise ReleaseSnapshotError(f"unreadable sidecar: {sidecar}") from e


# CalVer validation pattern (YYYY.MM format)
CALVER_PATTERN = re.compile(r"^\d{4}\.\d{1,2}$")


class ReleaseService:
    """
    Service for managing CalVer data releases.

    Features:
    - Thread pool for non-blocking file I/O
    - Automatic checksum calculation
    - Export to JSON with metadata
    """

    def __init__(self, db_session: Session):
        self.db: Session = db_session
        self._executor = get_thread_pool_executor()
        self.export_dir = Path(settings.EXPORT_DIR)

    def _get_zenodo_service(self) -> ZenodoService | None:
        """Create ZenodoService if configured, else return None."""
        token = settings.ZENODO_API_TOKEN
        if token is None:
            return None
        token_value = token.get_secret_value()
        if not token_value:
            return None
        return ZenodoService(
            api_token=token_value,
            sandbox=settings.ZENODO_SANDBOX,
            community=settings.ZENODO_COMMUNITY,
        )

    async def create_release(
        self, version: str, user_id: int, release_notes: str = ""
    ) -> DataRelease:
        """
        Create a draft release.

        Args:
            version: CalVer version string (e.g., "2025.10")
            user_id: ID of user creating the release
            release_notes: Optional release notes

        Returns:
            DataRelease: Created draft release

        Raises:
            ValueError: If version format is invalid or already exists
        """
        await logger.info("Creating draft release", version=version, user_id=user_id)

        # Validate CalVer format
        if not CALVER_PATTERN.match(version):
            raise ValueError(f"Version must be CalVer format YYYY.MM, got: {version}")

        def insert() -> DataRelease:
            # Check if version already exists
            existing = self.db.query(DataRelease).filter_by(version=version).first()
            if existing:
                raise ValueError(f"Release version {version} already exists")

            release = DataRelease(version=version, status="draft", release_notes=release_notes)
            self.db.add(release)
            self.db.commit()
            self.db.refresh(release)
            return release

        release = await run_in_threadpool(insert)

        await logger.info("Draft release created", version=version, release_id=release.id)

        return release

    @contextmanager
    def _locked(self, release_id: int, wait: bool = False) -> Iterator[DataRelease]:
        """The release, locked for the body of the ``with``, which must not await.

        Commits at the end and rolls back on any error, so that no lock outlives the body.
        A lock held elsewhere is a conflict at once, because most callers run on the event loop;
        with ``wait`` (in a thread, or for the short write of a claimed release), after two seconds.
        """
        try:
            if wait:
                self.db.execute(text("SET LOCAL lock_timeout = '2s'"))
            try:
                release = self.db.get(
                    DataRelease,
                    release_id,
                    with_for_update=True if wait else {"nowait": True},
                    populate_existing=True,
                )
            except OperationalError as e:
                if getattr(e.orig, "pgcode", None) != "55P03":  # lock_not_available
                    raise
                raise ResourceConflictError(
                    "Release", "another request is changing it, try again"
                ) from e
            if release is None:
                raise ValueError(f"Release {release_id} not found")
            yield cast(DataRelease, release)
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _update_claimed(self, release_id: int, claim: datetime, **values: Any) -> DataRelease:
        """Commit values to a release that this publish attempt still holds."""
        with self._locked(release_id, wait=True) as release:
            if release.status != "publishing" or release.publish_started_at != claim:
                raise ReleasePublishError("Another publish attempt has taken over this release")
            for name, value in values.items():
                setattr(release, name, value)
        return release

    async def publish_release(self, release_id: int, user_id: int | None) -> DataRelease:
        """
        Publish a release by exporting an immutable snapshot of the current genes.

        This performs the following steps:
        1. Claims the draft by setting its status to "publishing", so that only one attempt runs
        2. Exports current genes to a JSON file (the release's immutable snapshot) and
           calculates its SHA256 checksum
        3. Mints a DOI via Zenodo, if configured; its deposition and DOI are stored at once
        4. Updates release record with metadata

        After a failure the release is a draft again. After a crash it stays in "publishing"
        and can be published again once PUBLISH_LEASE has passed. A new attempt goes on with the
        snapshot, the Zenodo deposition and the DOI of an earlier one that got as far as Zenodo.

        Live gene rows are not modified: publishing must not retire current genes
        (#288). Release contents are served from the export file.

        Args:
            release_id: ID of release to publish
            user_id: ID of user publishing

        Returns:
            DataRelease: Published release with export metadata

        Raises:
            ValueError: If release not found or already published
            ResourceConflictError: If the release is being published
            ReleasePublishError: If publishing had to stop
        """
        publish_time = datetime.now(timezone.utc)
        with self._locked(release_id) as release:
            version = release.version
            if release.status == "published":
                raise ValueError(f"Release {version} already published")
            if release.status == "publishing" and release.publish_started_at:
                free_at = release.publish_started_at + PUBLISH_LEASE
                if publish_time < free_at:
                    raise ResourceConflictError(
                        "Release",
                        f"{version} is being published. If that attempt was cut off, "
                        f"publish again after {free_at:%Y-%m-%d %H:%M} UTC",
                    )
            release.status = "publishing"
            release.publish_started_at = publish_time

        try:
            await logger.info(
                "Publishing release", version=version, release_id=release_id, user_id=user_id
            )
            async with asyncio.timeout(PUBLISH_TIMEOUT.total_seconds()):
                metadata = await self._export_and_mint(release_id, publish_time)
            release = self._update_claimed(
                release_id,
                publish_time,
                status="published",
                publish_started_at=None,
                published_by_id=user_id,
                **metadata,
            )
            self.db.refresh(release)
        except BaseException as e:  # a cancelled attempt must also give the release back
            self.db.rollback()
            logger.sync_error(
                "Release publish failed",
                error=repr(e),
                version=version,
                release_id=release_id,
            )
            try:
                self._update_claimed(
                    release_id, publish_time, status="draft", publish_started_at=None
                )
            except Exception as reset_error:
                logger.sync_error(
                    "Release could not be returned to draft; it can be published again "
                    "after the publish lease",
                    error=reset_error,
                    release_id=release_id,
                )
                self.db.rollback()
            if isinstance(e, TimeoutError):
                raise ReleasePublishError("Publishing took too long and was stopped") from e
            raise

        await logger.info(
            "Release published successfully",
            version=release.version,
            gene_count=release.gene_count,
            doi=release.doi,
            checksum=str(release.export_checksum)[:16] + "...",
        )
        return release

    async def _export_and_mint(self, release_id: int, publish_time: datetime) -> dict[str, Any]:
        """Export the claimed release and mint its DOI; returns the metadata still to be stored."""
        release = cast(DataRelease, self.db.get(DataRelease, release_id))
        version = release.version
        release_notes = release.release_notes or ""
        doi = release.doi
        deposition_id = release.zenodo_deposition_id
        self.db.commit()

        loop = asyncio.get_running_loop()
        zenodo = self._get_zenodo_service()
        store_error: Exception | None = None
        abandoned = threading.Event()
        try:
            deposition: dict[str, Any] | None = None
            if deposition_id and not doi:
                # An earlier attempt got this far; the DOI may exist already
                deposition = await self._earlier_deposition(zenodo, deposition_id)
                if deposition and deposition["submitted"]:
                    doi = deposition["doi"]

            # What Zenodo publishes, now or late, must be the file that this release serves
            if doi or deposition:
                stored = await self._stored_snapshot(release_id, doi)
                if doi:
                    self._store_doi(release_id, publish_time, version, stored, doi)
                    await logger.info("Keeping DOI of an earlier attempt", version=version, doi=doi)
                    return {}

            # Read off the event loop (inline on self.db only inside a test savepoint, so
            # that uncommitted rows stay visible)
            if deposition:
                snapshot = stored
            elif self._in_savepoint():
                snapshot = self._export_snapshot(self.db, version, publish_time)
            else:
                snapshot = await loop.run_in_executor(
                    self._executor, self._export_snapshot, None, version, publish_time, abandoned
                )

            if zenodo is None:
                logger.sync_debug("Zenodo not configured, skipping DOI minting", version=version)
                return snapshot

            def store_deposition(new_id: int) -> None:
                nonlocal store_error
                try:
                    self._update_claimed(
                        release_id, publish_time, zenodo_deposition_id=new_id, **snapshot
                    )
                except Exception as e:
                    store_error = e
                    raise

            try:
                minted = await zenodo.mint_doi_for_release(
                    version=version,
                    export_file_path=Path(snapshot["export_file_path"]),
                    gene_count=snapshot["gene_count"],
                    release_notes=release_notes,
                    deposition=deposition,
                    on_deposition=store_deposition,
                )
            except MintOutcomeUnknownError as e:
                raise ReleasePublishError(
                    "Zenodo did not confirm whether the DOI was minted. Publish again later "
                    "to find out; no second DOI will be minted"
                ) from e
            except Exception as e:
                if store_error is not None:
                    # Not Zenodo's failure, and publishing is final: better try again
                    raise ReleasePublishError(
                        "The release could not be updated, so no DOI was minted. Publish again"
                    ) from store_error
                # DOI minting failure should NOT block release publish
                await logger.warning(
                    "Zenodo DOI minting failed, continuing without DOI",
                    error=str(e),
                    version=version,
                )
                return snapshot

            # A DOI cannot be withdrawn: store it before anything else can fail
            self._store_doi(release_id, publish_time, version, snapshot, minted["doi"])
            await logger.info("DOI minted for release", version=version, doi=minted["doi"])
            return {}
        finally:
            abandoned.set()  # a cancelled export goes on in its thread
            if zenodo:
                await zenodo.close()

    async def _earlier_deposition(
        self, zenodo: ZenodoService | None, deposition_id: int
    ) -> dict[str, Any] | None:
        """State of the deposition that an earlier publish attempt created."""
        if zenodo is None:
            raise ReleasePublishError(
                f"An earlier publish attempt created Zenodo deposition {deposition_id}. Set "
                "ZENODO_API_TOKEN so that its state can be checked"
            )
        try:
            return await zenodo.get_deposition(deposition_id)
        except Exception as e:
            raise ReleasePublishError(
                f"Could not check whether Zenodo deposition {deposition_id} of an earlier "
                "publish attempt has a DOI. Try again later"
            ) from e

    async def _stored_snapshot(self, release_id: int, doi: str | None) -> dict[str, Any]:
        """The snapshot that an earlier publish attempt sent to Zenodo, if it is still intact."""
        release = cast(DataRelease, self.db.get(DataRelease, release_id))
        version = release.version
        snapshot = {name: getattr(release, name) for name in SNAPSHOT_COLUMNS}
        self.db.commit()

        path = resolve_export_path(version, snapshot["export_file_path"])
        checksum = snapshot["export_checksum"]
        loop = asyncio.get_running_loop()
        if (
            path is None
            or not path.is_file()
            or await loop.run_in_executor(self._executor, self._calculate_checksum, path)
            != checksum
        ):
            name = f"{_export_file_name(version)} (SHA-256 {checksum})"
            raise ReleasePublishError(
                f"DOI {doi} was minted for {name}, which is missing or changed. Restore it from "
                "the Zenodo record, then publish again"
                if doi
                else f"{name}, which an earlier publish attempt sent to Zenodo, is missing or "
                "changed. Restore it and publish again, or delete this draft and create it again"
            )
        return snapshot | {"export_file_path": str(path)}

    def _store_doi(
        self,
        release_id: int,
        publish_time: datetime,
        version: str,
        snapshot: dict[str, Any],
        doi: str,
    ) -> None:
        self._update_claimed(
            release_id,
            publish_time,
            doi=doi,
            citation_text=ZenodoService.generate_citation_text(
                version=version,
                gene_count=snapshot["gene_count"],
                doi=doi,
                published_at=snapshot["published_at"].isoformat(),
            ),
            **snapshot,
        )

    def _export_snapshot(
        self,
        db: Session | None,
        version: str,
        publish_time: datetime,
        abandoned: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Write the export files; returns the release columns that describe them.

        Without a session, opens one of its own for the time of reading.
        """
        if db is not None:
            payload = self._fetch_export_payload(db, version, publish_time)
        else:
            with SessionLocal() as own:
                payload = self._fetch_export_payload(own, version, publish_time)
        export_data, gene_count, association_count, no_association_count = payload
        export_path, checksum = self._write_export_files(version, export_data, abandoned)
        return {
            "published_at": publish_time,
            "export_file_path": str(export_path),
            "export_checksum": checksum,
            "gene_count": gene_count,
            "association_count": association_count,
            "no_association_count": no_association_count,
        }

    def _in_savepoint(self) -> bool:
        """True when self.db runs inside a session or external connection savepoint (test harness)."""
        if self.db.in_nested_transaction():
            return True
        bind = getattr(self.db, "bind", None)
        return isinstance(bind, Connection) and bind.in_transaction()

    def _curated_by_gene(
        self, db: Session
    ) -> tuple[dict[int, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
        """Published associations and active no-association assessments by gene id, in the
        public /api/curation/associations shapes; an assessment only for a gene without a
        published association, as the public API shows it (#546)."""
        rows, _ = gda_service.list_records(
            db, published_only=True, gene_symbol=None, status=None, limit=None, offset=0
        )
        context = gda_service.published_context(db, rows) if rows else {}
        associations: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            response = AssociationResponse.model_validate(
                gda_service.to_response(r) | context[r.id]
            )
            associations.setdefault(r.gene_id, []).append(response.model_dump(mode="json"))
        assessments = (
            db.query(Assessment)
            .options(selectinload(Assessment.gene))
            .filter(Assessment.status == "active")
        )
        no_association = {
            a.gene_id: NoAssociationResponse.model_validate(
                gda_service.assessment_to_response(a)
            ).model_dump(mode="json")
            for a in assessments
            if a.gene_id not in associations
        }
        return associations, no_association

    def _fetch_export_payload(
        self, db: Session, version: str, timestamp: datetime
    ) -> tuple[dict[str, Any], int, int, int]:
        """Read current genes, scores, evidence, annotations, and curations using ``db``."""
        # Scores are exported next to live evidence and checksummed: they must match (#367)
        if not refresh_score_views(db):
            raise RuntimeError("Could not refresh gene_scores; refusing to export stale scores")

        # Query current genes (valid_to = 'infinity') with comprehensive data
        # Includes scores, evidence, and annotations for research reproducibility
        result = db.execute(
            text("""
                SELECT
                    g.id,
                    g.approved_symbol,
                    g.hgnc_id,
                    g.aliases,
                    g.valid_from,
                    -- Gene scores from materialized view
                    gs.raw_score,
                    gs.percentage_score,
                    gs.evidence_tier,
                    gs.evidence_group,
                    gs.source_scores,
                    -- Aggregate evidence from all sources
                    (
                        SELECT jsonb_agg(
                            jsonb_build_object(
                                'source_name', ge.source_name,
                                'source_detail', ge.source_detail,
                                'evidence_data', ge.evidence_data,
                                'evidence_date', ge.evidence_date,
                                'created_at', ge.created_at
                            )
                            -- a fixed order keeps the checksum reproducible
                            ORDER BY ge.source_name, ge.source_detail, ge.id
                        )
                        FROM gene_evidence ge
                        WHERE ge.gene_id = g.id
                    ) as evidence,
                    -- Aggregate annotations from all sources
                    (
                        SELECT jsonb_agg(
                            jsonb_build_object(
                                'source', ga.source,
                                'annotations', ga.annotations,
                                'created_at', ga.created_at
                            )
                            ORDER BY ga.source, ga.id
                        )
                        FROM gene_annotations ga
                        WHERE ga.gene_id = g.id
                    ) as annotations
                FROM genes g
                LEFT JOIN gene_scores gs ON g.id = gs.gene_id
                WHERE g.valid_to = 'infinity'::timestamptz
                ORDER BY g.approved_symbol, g.id
            """)
        )
        genes = result.fetchall()
        associations, no_association = self._curated_by_gene(db)
        exported = [g.id for g in genes]
        association_count = sum(len(associations.get(i, [])) for i in exported)
        no_association_count = sum(i in no_association for i in exported)

        # Build comprehensive export structure
        export_data = {
            "version": version,
            "release_date": timestamp.isoformat(),
            "gene_count": len(genes),
            "metadata": {
                "format": "CalVer",
                "schema_version": "2.1",
                "description": "Kidney Genetics Database - Point-in-time snapshot with comprehensive evidence",
                "association_count": association_count,
                "no_association_count": no_association_count,
            },
            "genes": [
                {
                    "approved_symbol": row.approved_symbol,
                    "hgnc_id": row.hgnc_id,
                    "aliases": row.aliases,
                    "scores": {
                        "raw_score": float(row.raw_score) if row.raw_score is not None else None,
                        "percentage_score": float(row.percentage_score)
                        if row.percentage_score is not None
                        else None,
                        "evidence_tier": row.evidence_tier,
                        "evidence_group": row.evidence_group,
                        "source_scores": row.source_scores,
                    }
                    if row.raw_score is not None
                    else None,
                    "evidence": row.evidence,
                    "annotations": row.annotations,
                    "curated_associations": associations.get(row.id, []),
                    "no_association": no_association.get(row.id),
                    "temporal": {
                        "valid_from": row.valid_from.isoformat() if row.valid_from else None,
                        "valid_to": "infinity",  # as selected; psycopg2 returns year 9999
                    },
                }
                for row in genes
            ],
        }
        return export_data, len(genes), association_count, no_association_count

    def _write_export_files(
        self, version: str, export_data: dict[str, Any], abandoned: threading.Event | None = None
    ) -> tuple[Path, str]:
        """Write export JSON + sidecar and compute SHA256 checksum (pure file I/O, thread-safe)."""
        self.export_dir.mkdir(exist_ok=True, parents=True)
        export_file = self.export_dir / _export_file_name(version)

        logger.sync_info("Exporting release to JSON", version=version, file_path=str(export_file))

        _write_json(export_file, export_data, abandoned, indent=2)
        _write_sidecar(export_file, export_data["genes"], abandoned)
        checksum = self._calculate_checksum(export_file)

        logger.sync_info(
            "Export completed",
            version=version,
            gene_count=export_data["gene_count"],
            file_size_bytes=export_file.stat().st_size,
        )
        return export_file, checksum

    def _export_release_sync(self, version: str, timestamp: datetime) -> tuple[Path, int, int, int]:
        """
        Export genes to JSON file (synchronous helper; kept directly callable).

        Exports all genes with valid_to = 'infinity' (current genes).
        Also writes the identifiers-only sidecar served by get_release_genes.
        """
        export_data, gene_count, association_count, no_association_count = (
            self._fetch_export_payload(self.db, version, timestamp)
        )
        export_file, _ = self._write_export_files(version, export_data)
        return export_file, gene_count, association_count, no_association_count

    @staticmethod
    def _calculate_checksum(file_path: str | Path) -> str:
        """
        Calculate SHA256 checksum of file.

        Args:
            file_path: Path to file

        Returns:
            str: Hexadecimal SHA256 checksum
        """
        logger.sync_debug(f"Calculating checksum for {file_path}")

        sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            # Read in chunks to handle large files
            for chunk in iter(lambda: f.read(8192), b""):
                sha256.update(chunk)

        checksum = sha256.hexdigest()
        logger.sync_debug(f"Checksum calculated: {checksum[:16]}...")
        return checksum

    async def update_release(
        self, release_id: int, version: str | None = None, release_notes: str | None = None
    ) -> DataRelease:
        """
        Update a draft release.

        Args:
            release_id: ID of release to update
            version: New CalVer version (optional)
            release_notes: New release notes (optional)

        Returns:
            DataRelease: Updated release

        Raises:
            ValueError: If release not found, not an editable draft, or version exists
        """

        def update() -> DataRelease:
            with self._locked(release_id, wait=True) as release:
                if release.status == "published":
                    raise ValueError("Cannot update published release")
                if release.status != "draft":
                    raise ValueError("Cannot update a release while it is being published")
                if release.doi or release.zenodo_deposition_id:
                    raise ValueError(
                        "Cannot update a release that an earlier publish attempt sent to Zenodo; "
                        "publish it again"
                    )

                # Update version if provided and validate uniqueness
                if version is not None and version != release.version:
                    # Validate CalVer format
                    if not CALVER_PATTERN.match(version):
                        raise ValueError(f"Version must be CalVer format YYYY.MM, got: {version}")

                    # Check if new version already exists
                    existing = self.db.query(DataRelease).filter_by(version=version).first()
                    if existing:
                        raise ValueError(f"Release version {version} already exists")

                    release.version = version

                # Update release notes if provided
                if release_notes is not None:
                    release.release_notes = release_notes

            self.db.refresh(release)
            return release

        release = await run_in_threadpool(update)

        await logger.info("Draft release updated", version=release.version, release_id=release_id)

        return release

    async def delete_release(self, release_id: int) -> None:
        """
        Delete a draft release.

        Args:
            release_id: ID of release to delete

        Raises:
            ValueError: If release not found or not a draft without a DOI
            ReleasePublishError: If the release may have a DOI that is not known yet
        """
        # Ask Zenodo before taking the lock. Another publish attempt since then changes the
        # deposition or at least updated_at, and makes the answer worthless.
        checked = self.db.get(DataRelease, release_id, populate_existing=True)
        checked_id = checked.zenodo_deposition_id if checked and not checked.doi else None
        checked_at = checked.updated_at if checked else None
        self.db.commit()
        if checked_id:
            zenodo = self._get_zenodo_service()
            try:
                deposition = await self._earlier_deposition(zenodo, checked_id)
            finally:
                if zenodo:
                    await zenodo.close()
            if deposition and deposition["submitted"]:
                raise ReleasePublishError(
                    f"Cannot delete: Zenodo has minted DOI {deposition['doi']} for this release. "
                    "Publish it again to complete it"
                )
            settled_at = cast(datetime, checked_at) + ZENODO_SETTLE_TIME
            if deposition and datetime.now(timezone.utc) < settled_at:
                raise ReleasePublishError(
                    "Cannot delete yet: Zenodo may still mint the DOI of the last publish "
                    f"attempt. Publish again, or delete after {settled_at:%Y-%m-%d %H:%M} UTC"
                )

        with self._locked(release_id) as release:
            version = release.version
            if release.status == "published":
                raise ValueError(
                    "Cannot delete published release - they are immutable for data integrity"
                )
            if release.status != "draft":
                raise ValueError("Cannot delete a release while it is being published")
            if release.doi:
                raise ValueError(f"Cannot delete a release with a DOI ({release.doi}); publish it")
            if release.zenodo_deposition_id != checked_id or (
                checked_id and release.updated_at != checked_at
            ):
                raise ResourceConflictError("Release", "it has just been sent to Zenodo")
            self.db.delete(release)

        await logger.info("Draft release deleted", version=version, release_id=release_id)

    async def get_release_genes(
        self, version: str, limit: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        """
        Get genes from a specific release.

        Args:
            version: Release version
            limit: Maximum genes to return
            offset: Pagination offset

        Returns:
            dict: Release metadata and paginated genes

        Raises:
            ValueError: If release not found or not published
            ReleaseSnapshotError: If the export snapshot is missing or corrupt
        """

        def find() -> Any:
            row = (
                self.db.query(
                    DataRelease.status,
                    DataRelease.export_file_path,
                    DataRelease.export_checksum,
                    DataRelease.published_at,
                    DataRelease.gene_count,
                )
                .filter_by(version=version)
                .first()
            )
            self.db.commit()  # reading the snapshot needs no connection
            return row

        release = await run_in_threadpool(find)
        if not release:
            raise ValueError(f"Release {version} not found")

        if release.status != "published":
            raise ValueError(f"Release {version} not published yet")

        export_path = resolve_export_path(version, release.export_file_path)
        if export_path is None:
            raise ReleaseSnapshotError(f"release {version} has no export path")

        # Serve the snapshot written at publish time, not live rows (#288)
        loop = asyncio.get_event_loop()
        genes = await loop.run_in_executor(
            self._executor,
            _load_release_genes,
            str(export_path),
            release.export_checksum,
        )

        return {
            "version": version,
            "release_date": release.published_at.isoformat() if release.published_at else None,
            "total": release.gene_count,
            "limit": limit,
            "offset": offset,
            "genes": [dict(gene) for gene in genes[offset : offset + limit]],
        }
