"""
Shared base for the hybrid sources, whose evidence is uploaded as files.

Holds what DiagnosticPanels and Literature do identically. Reading a file's rows and merging a
gene's old and new records differ, and stay in the two sources.
"""

from datetime import datetime, timezone
from io import BytesIO
from typing import TYPE_CHECKING, Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.gene import Gene, GeneEvidence
from app.pipeline.sources.unified.base import UnifiedDataSource
from app.pipeline.sources.unified.filtering_utils import apply_memory_filter

if TYPE_CHECKING:
    from app.models.static_sources import StaticEvidenceUpload

logger = get_logger(__name__)

GENE_SYMBOL_FIELDS = (
    "symbol",
    "gene_symbol",
    "gene",
    "Gene",
    "GENE",
    "approved_symbol",
    "reported_as",
    "gene_name",
    "geneName",
    "SYMBOL",
    "Symbol",
)


def cell_text(value: Any) -> str | None:
    """Text of a scalar table cell; None for an empty cell (NaN, None) or a list/dict."""
    if value is None or isinstance(value, list | tuple | dict) or pd.isna(value):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # an integer column with an empty cell is read as float
    text = str(value)
    return text if text.strip() else None


class HybridUploadSource(UnifiedDataSource):
    """Base class of the sources that receive file uploads instead of fetching from an API."""

    def _get_default_ttl(self) -> int:
        """Get default TTL - manual uploads don't expire."""
        return 86400 * 365  # 1 year

    def is_kidney_related(self, record: dict[str, Any]) -> bool:
        """All manually uploaded data is considered kidney-related."""
        return True

    def _parse_csv(self, content: bytes, file_type: str) -> pd.DataFrame:
        """Parse CSV or TSV file."""
        sep = "\t" if file_type == "tsv" else ","
        return pd.read_csv(BytesIO(content), sep=sep)

    def _parse_excel(self, content: bytes) -> pd.DataFrame:
        """Parse Excel file."""
        return pd.read_excel(BytesIO(content))

    def _extract_gene_symbol(self, row: pd.Series) -> str | None:
        """Extract gene symbol from various possible field names."""
        for field in GENE_SYMBOL_FIELDS:
            if field in row.index:
                value = (cell_text(row[field]) or "").strip().upper()
                if value and value not in ("NA", "NULL", "NONE", "N/A", "UNKNOWN"):
                    return value
        return None

    def _start_upload_record(
        self,
        db: Session,
        file_hash: str | None,
        evidence_name: str | None,
        original_filename: str | None,
        uploaded_by: int | None,
        upload_metadata: dict[str, Any],
    ) -> "StaticEvidenceUpload | None":
        """Record the upload; None without a file hash (nothing to track) or a static source."""
        from app.models.static_sources import StaticEvidenceUpload, StaticSource

        if not file_hash:
            return None
        static_source = (
            db.query(StaticSource).filter(StaticSource.source_name == self.source_name).first()
        )
        if not static_source:
            return None
        upload_record = StaticEvidenceUpload(
            source_id=static_source.id,
            file_name=original_filename or "unknown",
            file_path=f"uploads/{self.source_name}/{original_filename or 'unknown'}",
            evidence_name=evidence_name or "unknown",
            file_hash=file_hash,
            original_filename=original_filename,
            upload_status="processing",
            uploaded_by=uploaded_by,
            upload_metadata=upload_metadata,
        )
        db.add(upload_record)
        db.flush()  # Get upload.id
        logger.sync_info(
            "Upload record created",
            upload_id=upload_record.id,
            source_name=self.source_name,
            evidence_name=evidence_name,
        )
        return upload_record

    def _finish_upload_record(
        self,
        upload_record: "StaticEvidenceUpload | None",
        gene_count: int,
        stats: dict[str, int],
    ) -> None:
        """Mark the upload completed with its gene counts."""
        if upload_record is None:
            return
        upload_record.upload_status = "completed"
        upload_record.gene_count = gene_count
        upload_record.genes_normalized = stats["created"] + stats["merged"]
        upload_record.genes_failed = stats["failed"]
        upload_record.processed_at = datetime.now(timezone.utc)
        logger.sync_info("Upload record updated", upload_id=upload_record.id, stats=stats)

    def _load_genes_and_evidence(
        self, db: Session, symbols: list[str], gene_ids: dict[str, int] | None
    ) -> tuple[dict[str, int], dict[int, GeneEvidence]]:
        """Gene ID per symbol, and this source's current evidence row per gene ID.

        Holds the source's evidence write lock from here on: the caller must commit before it
        awaits anything, or another upload on the same event loop would wait for it.
        """
        db.flush()  # a replace upload just removed the provider's old evidence in this session
        self._lock_evidence_writes(db)
        genes = db.execute(select(Gene).where(Gene.approved_symbol.in_(symbols))).scalars().all()
        gene_map: dict[str, int] = {g.approved_symbol: g.id for g in genes}
        # IDs from normalization win: a raw symbol like C5orf42 is no approved symbol (#366)
        gene_map.update(gene_ids or {})

        stmt = (
            select(GeneEvidence)
            .where(
                GeneEvidence.gene_id.in_(list(gene_map.values())),
                GeneEvidence.source_name == self.source_name,
            )
            .execution_options(populate_existing=True)
        )
        return gene_map, {e.gene_id: e for e in db.execute(stmt).scalars()}

    def _remove_below_threshold(
        self,
        db: Session,
        merged_gene_data: dict[int, dict[str, Any]],
        count_field: str,
        min_threshold: int,
        entity_name: str,
        stats: dict[str, int],
    ) -> None:
        """Drop genes with fewer than min_threshold entities, and delete their stored rows."""
        kept, filter_stats = apply_memory_filter(
            data_dict={str(gene_id): info["data"] for gene_id, info in merged_gene_data.items()},
            count_field=count_field,
            min_threshold=min_threshold,
            entity_name=entity_name,
            source_name=self.source_name,
        )
        for gene_id in [g for g in merged_gene_data if str(g) not in kept]:
            info = merged_gene_data.pop(gene_id)
            if info["record"] is not None:
                db.delete(info["record"])
                logger.sync_info(
                    "Removing gene below threshold",
                    gene_id=gene_id,
                    count=info["data"][count_field],
                    threshold=min_threshold,
                )
            stats["filtered"] += 1
        logger.sync_info(
            "Filter statistics",
            source=self.source_name,
            filtered_count=filter_stats.filtered_count,
            filter_rate=f"{filter_stats.filter_rate:.1f}%",
        )

    def _write_merged_evidence(
        self, db: Session, merged_gene_data: dict[int, dict[str, Any]], stats: dict[str, int]
    ) -> None:
        """Insert or update one evidence row per gene from ``{gene_id: {data, record}}``."""
        today = datetime.now(timezone.utc).date()
        for gene_id, info in merged_gene_data.items():
            record = info["record"]
            if record is None:
                db.add(
                    GeneEvidence(
                        gene_id=gene_id,
                        source_name=self.source_name,
                        source_detail=self._get_source_detail(info["data"]),
                        evidence_data=info["data"],
                        evidence_date=today,
                    )
                )
                stats["created"] += 1
            else:
                record.evidence_data = info["data"]
                record.source_detail = self._get_source_detail(info["data"])
                record.evidence_date = today
                stats["merged"] += 1
