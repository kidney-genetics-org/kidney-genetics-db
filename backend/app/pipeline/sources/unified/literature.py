"""
Unified Literature data source implementation.

This module provides a hybrid source that accepts file uploads for literature-based
gene data and properly aggregates evidence across multiple publications.
"""

import asyncio
import json
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import pandas as pd
from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.datasource_config import get_source_parameter
from app.core.logging import get_logger
from app.pipeline.sources.unified.filtering_utils import validate_threshold_config
from app.pipeline.sources.unified.hybrid_base import HybridUploadSource, cell_text

if TYPE_CHECKING:
    from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)

PUBLICATION_FIELDS = ("pmid", "title", "authors", "journal", "publication_date", "url", "doi")


class LiteratureSource(HybridUploadSource):
    """
    Hybrid data source for literature-based gene data.

    This source accepts file uploads (JSON, CSV, Excel) containing literature
    gene information and properly aggregates data across multiple publications.

    Key features:
    - Supports multiple file formats
    - Aggregates publications per gene
    - Merges evidence on re-upload (no duplicates)
    - Stores publication metadata
    """

    @property
    def source_name(self) -> str:
        return "Literature"

    @property
    def namespace(self) -> str:
        return "literature"

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize literature source."""
        super().__init__(cache_service, http_client, db_session, **kwargs)

        # Load filtering configuration
        raw_threshold = get_source_parameter("Literature", "min_publications", 1)
        self.min_publications = validate_threshold_config(
            raw_threshold, "publications", self.source_name
        )
        self.filtering_enabled = get_source_parameter(
            "Literature", "min_publications_enabled", False
        )

        logger.sync_info(
            f"{self.source_name} initialized with filtering",
            min_publications=self.min_publications,
            filtering_enabled=self.filtering_enabled,
        )

    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> Any:
        """
        Not used for Literature source - use parse_uploaded_file instead.

        This source receives file uploads rather than fetching from an API.
        """
        raise NotImplementedError("Literature source uses parse_uploaded_file() for file uploads")

    async def parse_uploaded_file(
        self,
        file_content: bytes,
        file_type: str,
        publication_id: str,
        tracker: "ProgressTracker | None" = None,
    ) -> pd.DataFrame:
        """
        Parse uploaded file and return DataFrame with publication metadata.

        Args:
            file_content: Raw file bytes
            file_type: File extension (json, csv, tsv, xlsx, xls)
            publication_id: Publication identifier (e.g., PMID)
            tracker: Optional progress tracker

        Returns:
            DataFrame with gene publication data
        """
        logger.sync_info(
            "Processing literature file", file_type=file_type, publication_id=publication_id
        )

        try:
            if file_type == "json":
                df = self._parse_json(file_content)
            elif file_type in ["csv", "tsv"]:
                df = self._parse_csv(file_content, file_type)
            elif file_type in ["xlsx", "xls"]:
                df = await asyncio.to_thread(self._parse_excel, file_content)  # (#363)
            else:
                raise ValueError(f"Unsupported file type: {file_type}")

            # Add publication identifier to each row
            df["publication_id"] = publication_id

            logger.sync_info(
                "Parsed gene entries", entry_count=len(df), publication_id=publication_id
            )
            return df

        except Exception as e:
            logger.sync_error(
                "Failed to parse literature file",
                publication_id=publication_id,
                error_detail=str(e),
            )
            raise

    def _parse_json(self, content: bytes) -> pd.DataFrame:
        """Parse JSON file format (handles literature scraper output)."""
        data = json.loads(content)

        if isinstance(data, dict):
            # Literature scraper output format - extract publication metadata and genes
            if "genes" in data:
                # Create records with both gene and publication data
                records = []
                pub_metadata = {k: v for k, v in data.items() if k not in ["genes"]}

                for gene in data["genes"]:
                    record = {**gene, **pub_metadata}
                    records.append(record)

                return pd.DataFrame(records)
            else:
                # Simple gene list
                return pd.DataFrame(data)
        elif isinstance(data, list):
            return pd.DataFrame(data)
        else:
            raise ValueError(f"Invalid JSON structure: expected dict or list, got {type(data)}")

    async def process_data(self, df: pd.DataFrame) -> dict[str, Any]:
        """
        Process DataFrame and aggregate publication data by gene.

        Args:
            df: DataFrame with gene publication data

        Returns:
            Dictionary mapping gene symbols to aggregated evidence
        """

        def make_default_entry() -> dict[str, Any]:
            return {"publications": set(), "publication_details": {}, "hgnc_ids": set()}

        gene_data: dict[str, dict[str, Any]] = defaultdict(make_default_entry)

        for idx, row in df.iterrows():
            try:
                # Extract gene symbol
                symbol = self._extract_gene_symbol(row)
                if not symbol:
                    continue

                # Track publication ID
                pub_id = cell_text(row.get("publication_id"))
                if pub_id:
                    gene_data[symbol]["publications"].add(pub_id)

                # Extract and store publication metadata
                pub_details = self._extract_publication_metadata(row)
                if pub_details:
                    gene_data[symbol]["publication_details"].update(pub_details)

                # Track HGNC ID if available
                hgnc_id = cell_text(row.get("hgnc_id"))  # an empty CSV cell is NaN, not an ID
                if hgnc_id:
                    gene_data[symbol]["hgnc_ids"].add(hgnc_id)

            except Exception as e:
                logger.sync_warning(
                    "Error processing literature row", row_index=idx, error_detail=str(e)
                )
                continue

        # Convert to serializable format
        result = {}
        for symbol, data in gene_data.items():
            result[symbol] = {
                "publications": sorted(data["publications"]),
                "publication_details": data["publication_details"],
                "publication_count": len(data["publications"]),
                "hgnc_ids": sorted(data["hgnc_ids"]),
            }

        logger.sync_info("Processed unique genes from literature", unique_gene_count=len(result))
        return result

    def _get_source_detail(self, evidence_data: dict[str, Any]) -> str:
        """Generate source detail string for literature evidence."""
        pub_count = evidence_data.get("publication_count", 0)
        publications = evidence_data.get("publications", [])

        if pub_count == 1 and publications:
            pub_id = publications[0]
            pub_details = evidence_data.get("publication_details", {})
            if pub_id in pub_details:
                title = pub_details[pub_id].get("title", "Unknown")
                journal = pub_details[pub_id].get("journal", "Unknown Journal")
                return f"Literature: {title[:50]}... ({journal})"

        return f"Literature: {pub_count} publications"

    async def store_evidence(
        self,
        db: Session,
        gene_data: dict[str, Any],
        source_detail: str | None = None,
        file_hash: str | None = None,
        original_filename: str | None = None,
        uploaded_by: int | None = None,
        mode: str = "merge",
        gene_ids: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Store evidence with MERGE semantics and filtering for literature sources."""

        if not gene_data:
            return {"merged": 0, "created": 0, "failed": 0, "filtered": 0}

        upload_record = self._start_upload_record(
            db, file_hash, source_detail, original_filename, uploaded_by, {"mode": mode}
        )
        stats = {"merged": 0, "created": 0, "failed": 0, "filtered": 0}
        gene_map, existing_map = self._load_genes_and_evidence(db, list(gene_data), gene_ids)

        # First pass: merge data in memory
        merged_gene_data: dict[int, dict[str, Any]] = {}

        for symbol, data in gene_data.items():
            gene_id = gene_map.get(symbol)
            if not gene_id:
                logger.sync_warning("Gene not found in database", symbol=symbol)
                stats["failed"] += 1
                continue

            # Two source symbols can resolve to one gene: merge onto the earlier one (#366)
            prev = merged_gene_data.get(gene_id)
            record = prev["record"] if prev else existing_map.get(gene_id)
            current = prev["data"] if prev else (record.evidence_data or {} if record else {})

            publications = sorted(
                set(current.get("publications", [])) | set(data.get("publications", []))
            )
            # Older uploads stored an empty HGNC cell as "nan"
            hgnc_ids = set(current.get("hgnc_ids", [])) | set(data.get("hgnc_ids", []))
            merged_gene_data[gene_id] = {
                "data": {
                    "publications": publications,
                    "publication_count": len(publications),
                    "publication_details": {
                        **current.get("publication_details", {}),
                        **data.get("publication_details", {}),
                    },
                    "hgnc_ids": sorted(hgnc_ids - {"nan"}),
                },
                "record": record,
            }

        # Apply filtering if enabled
        if self.filtering_enabled and self.min_publications > 1:
            self._remove_below_threshold(
                db,
                merged_gene_data,
                "publication_count",
                self.min_publications,
                "publications",
                stats,
            )

        self._write_merged_evidence(db, merged_gene_data, stats)
        self._finish_upload_record(upload_record, len(gene_data), stats)

        return stats

    def _extract_publication_metadata(self, row: pd.Series) -> dict[str, dict[str, Any]]:
        """Extract publication metadata from row."""
        metadata: dict[str, dict[str, Any]] = {}
        pub_id = cell_text(row.get("publication_id"))
        if not pub_id:
            return metadata

        pub_data: dict[str, Any] = {}
        for field in PUBLICATION_FIELDS:
            value = row.get(field)
            if field == "authors" and isinstance(value, list):
                pub_data[field] = value
            elif (cell := cell_text(value)) is not None:
                pub_data[field] = cell
        if pub_data:
            metadata[pub_id] = pub_data

        return metadata
