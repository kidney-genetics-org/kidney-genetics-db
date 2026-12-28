"""
Unified GenCC data source implementation.

This module replaces the previous three implementations (gencc.py, gencc_async.py,
gencc_cached.py) with a single, async-first implementation using the unified
data source architecture.
"""

import asyncio
from datetime import datetime, timezone
from io import BytesIO
from typing import TYPE_CHECKING, Any

import pandas as pd
from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.datasource_config import get_source_parameter, matches_kidney_keyword
from app.core.logging import get_logger
from app.pipeline.sources.unified.base import UnifiedDataSource
from app.pipeline.sources.unified.kidney_assertions import (
    KidneyAssertionIndex,
    ciliopathy_match,
    load_kidney_assertion_index,
    missing_index_warning,
)

if TYPE_CHECKING:
    from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)


class GenCCUnifiedSource(UnifiedDataSource):
    """
    Unified GenCC client with intelligent caching and async processing.

    Features:
    - Async-first design
    - Persistent caching with ETags
    - Kidney-specific filtering
    - Comprehensive gene-disease relationship processing
    """

    kidney_index: KidneyAssertionIndex | None = None  # set per run in process_data (#438)

    @property
    def source_name(self) -> str:
        return "GenCC"

    @property
    def namespace(self) -> str:
        return "gencc"

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize GenCC client with caching and HTTP services."""
        super().__init__(cache_service, http_client, db_session, **kwargs)

        # GenCC configuration
        self.download_url = get_source_parameter(
            "GenCC",
            "download_url",
            "https://thegencc.org/download/action/submissions-export-xlsx",
        )

        # Kidney-related keywords for filtering from config
        self.kidney_keywords = get_source_parameter(
            "GenCC",
            "kidney_keywords",
            [
                "kidney",
                "renal",
                "nephro",
                "glomerul",
                "polycystic",
                "alport",
                "nephritis",
                "cakut",
            ],
        )

        # GenCC classification weights for evidence scoring from config
        self.classification_weights = get_source_parameter(
            "GenCC",
            "classification_weights",
            {
                "Definitive": 1.0,
                "Strong": 0.8,
                "Moderate": 0.6,
                "Supportive": 0.5,
                "Limited": 0.3,
                "Disputed Evidence": 0.1,
                "No Known Disease Relationship": 0.0,
                "Refuted Evidence": 0.0,
            },
        )

        logger.sync_info("GenCCUnifiedSource initialized", cache_ttl=self.cache_ttl)

    def _incomplete_reason(self) -> str | None:
        return missing_index_warning(self.kidney_index)

    def _get_default_ttl(self) -> int:
        """Get default TTL for GenCC data."""
        return int(get_source_parameter("GenCC", "cache_ttl", 43200))

    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> pd.DataFrame:
        """
        Fetch GenCC submissions Excel file with intelligent caching.

        Uses unified caching with automatic retry logic.

        Returns:
            Pandas DataFrame with GenCC submissions
        """

        async def _fetch_gencc_data() -> pd.DataFrame:
            """Internal function to fetch GenCC data."""
            logger.sync_info("Downloading GenCC submissions", download_url=self.download_url)
            logger.sync_info(
                "Starting download", estimated_time="30-60 seconds", file_size="~3.6MB"
            )

            if self.http_client is None:
                raise RuntimeError("HTTP client not initialized")

            # Use cached HTTP client for download
            response = await self.http_client.get(
                self.download_url,
                timeout=120,  # Longer timeout for large file
            )

            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}: Failed to download GenCC file")

            # Parse Excel file from response content
            # Off the event loop: parsing ~25k rows blocks it for seconds (#363)
            result: pd.DataFrame = await asyncio.to_thread(pd.read_excel, BytesIO(response.content))
            logger.sync_info("Parsed GenCC Excel file", total_submissions=len(result))

            # Log column structure for debugging
            logger.sync_info("GenCC columns preview", columns=list(result.columns)[:10])

            return result

        # Use unified caching pattern
        cache_key = "excel_file"
        cached_data = await self.fetch_with_cache(
            cache_key=cache_key, fetch_func=_fetch_gencc_data, ttl=self.cache_ttl
        )
        df: pd.DataFrame = cached_data

        logger.sync_info("GenCC data ready", submission_count=len(df))
        return df

    async def process_data(self, df: pd.DataFrame) -> dict[str, Any]:
        """
        Process GenCC DataFrame into structured gene information.

        Args:
            df: Raw GenCC submissions DataFrame

        Returns:
            Dictionary mapping gene symbols to aggregated gene data
        """
        self.kidney_index = await load_kidney_assertion_index(getattr(self, "db_session", None))
        return await asyncio.to_thread(self._process_rows, df)  # iterrows blocks (#363)

    def _process_rows(self, df: pd.DataFrame) -> dict[str, Any]:
        """Synchronous body of process_data, run in a worker thread."""
        logger.sync_info("Processing GenCC submissions", submission_count=len(df))

        gene_data_map = {}
        kidney_related_count = 0

        for idx, row in df.iterrows():
            # Filter for kidney-related submissions
            kidney_match = self.kidney_match(row)
            if kidney_match is None:
                continue

            kidney_related_count += 1

            # Extract gene information
            gene_info = self._extract_gene_info(row)
            if not gene_info:
                logger.sync_debug("Failed to extract gene info from row", row_index=idx)
                continue

            gene_info["kidney_match"] = kidney_match
            symbol = gene_info["symbol"]

            # Aggregate by gene symbol
            if symbol not in gene_data_map:
                gene_data_map[symbol] = {
                    "hgnc_id": gene_info["hgnc_id"],
                    "submissions": [],
                    "diseases": set(),
                    "classifications": set(),
                    "submitters": set(),
                    "modes_of_inheritance": set(),
                }

            # Add this submission to the gene's data
            gene_data_map[symbol]["submissions"].append(gene_info)
            gene_data_map[symbol]["diseases"].add(gene_info["disease_name"])
            gene_data_map[symbol]["classifications"].add(gene_info["classification"])
            gene_data_map[symbol]["submitters"].add(gene_info["submitter"])

            if gene_info["mode_of_inheritance"]:
                gene_data_map[symbol]["modes_of_inheritance"].add(gene_info["mode_of_inheritance"])

        # Convert sets to lists for JSON serialization
        for _symbol, data in gene_data_map.items():
            for key in ["diseases", "classifications", "submitters", "modes_of_inheritance"]:
                data[key] = list(data[key])

            # Add metadata
            data["submission_count"] = len(data["submissions"])
            data["kidney_filter"] = "keyword_only" if self.kidney_index is None else "ontology"
            data["last_updated"] = datetime.now(timezone.utc).isoformat()

            # Calculate evidence score based on classifications
            data["evidence_score"] = self._calculate_evidence_score(data["classifications"])

        logger.sync_info(
            "GenCC processing complete",
            kidney_related_submissions=kidney_related_count,
            unique_genes=len(gene_data_map),
        )

        return gene_data_map

    def is_kidney_related(self, record: dict[str, Any] | pd.Series) -> bool:
        """Check if a GenCC submission is kidney-related."""
        return self.kidney_match(record) is not None

    def kidney_match(self, record: dict[str, Any] | pd.Series) -> str | None:
        """Why a submission is kidney-related (keyword, hpo_panel, keyword_panel) or None."""
        text = self._disease_text(record)
        if matches_kidney_keyword(text, self.kidney_keywords):
            return "keyword"
        symbol = record.get("gene_symbol") or record.get("submitted_as_hgnc_symbol")
        if self.kidney_index is not None:
            ids = [record.get("disease_curie"), record.get("disease_original_curie")]
            if isinstance(symbol, str) and self.kidney_index.matches(symbol, ids):
                return "hpo_panel"
        return ciliopathy_match(self.kidney_index, symbol, text)

    def _disease_text(self, record: dict[str, Any] | pd.Series) -> str:
        """Lower-cased disease and description text of a GenCC submission."""
        # Fields to check for kidney keywords
        text_fields: list[str] = []

        # GenCC-specific field names for disease information
        disease_fields = [
            "disease_title",
            "disease_original_title",
            "submitted_as_disease_name",
            "disease_name",
            "condition",
            "disease",
            "phenotype",
            "disorder",
        ]

        # Handle both pd.Series and dict
        if isinstance(record, pd.Series):
            for field in disease_fields:
                if field in record.index and pd.notna(record[field]):
                    text_fields.append(str(record[field]).lower())

            # Also check description fields
            for field in record.index:
                if "description" in str(field).lower() and pd.notna(record[field]):
                    text_fields.append(str(record[field]).lower())
        else:
            # Handle dict case
            for field in disease_fields:
                if field in record and record[field] is not None:
                    text_fields.append(str(record[field]).lower())

            # Also check description fields
            for field in record.keys():
                if "description" in str(field).lower() and record[field] is not None:
                    text_fields.append(str(record[field]).lower())

        return " ".join(text_fields)

    def _extract_gene_info(self, row: pd.Series) -> dict[str, Any] | None:
        """
        Extract gene information from GenCC submission row.

        Args:
            row: DataFrame row with GenCC submission

        Returns:
            Gene information dictionary or None if invalid
        """
        try:
            # Extract gene symbol
            symbol = None
            gene_fields = [
                "gene_symbol",
                "submitted_as_hgnc_symbol",
                "symbol",
                "gene",
                "hgnc_symbol",
            ]
            for field in gene_fields:
                if field in row.index and pd.notna(row[field]):
                    symbol = str(row[field]).strip()
                    break

            if not symbol:
                return None

            # Extract HGNC ID
            hgnc_id = None
            hgnc_fields = ["submitted_as_hgnc_id", "hgnc_id", "hgnc"]
            for field in hgnc_fields:
                if field in row.index and pd.notna(row[field]):
                    hgnc_id = str(row[field]).strip()
                    break

            # Extract disease information
            disease_name = ""
            disease_fields = [
                "disease_title",
                "disease_original_title",
                "submitted_as_disease_name",
                "disease_name",
                "condition",
                "disease",
                "phenotype",
            ]
            for field in disease_fields:
                if field in row.index and pd.notna(row[field]):
                    disease_name = str(row[field]).strip()
                    break

            # Extract classification
            classification = ""
            classification_fields = [
                "classification_title",
                "submitted_as_classification_name",
                "classification",
                "validity",
                "confidence",
            ]
            for field in classification_fields:
                if field in row.index and pd.notna(row[field]):
                    classification = str(row[field]).strip()
                    break

            # Extract submitter
            submitter = ""
            submitter_fields = [
                "submitter_title",
                "submitted_as_submitter_name",
                "submitter",
                "source",
                "submitting_organization",
            ]
            for field in submitter_fields:
                if field in row.index and pd.notna(row[field]):
                    submitter = str(row[field]).strip()
                    break

            # Extract mode of inheritance
            mode_of_inheritance = ""
            moi_fields = [
                "moi_title",
                "submitted_as_moi_name",
                "mode_of_inheritance",
                "inheritance",
                "moi",
            ]
            for field in moi_fields:
                if field in row.index and pd.notna(row[field]):
                    mode_of_inheritance = str(row[field]).strip()
                    break

            # Extract submission date
            submission_date = ""
            date_fields = [
                "submitted_as_date",
                "submitted_run_date",
                "date",
                "submission_date",
                "last_updated",
            ]
            for field in date_fields:
                if field in row.index and pd.notna(row[field]):
                    submission_date = str(row[field]).strip()
                    break

            # Handle NaN values in raw data
            raw_data = row.to_dict()
            # Replace NaN values with None for JSON serialization
            for key, value in raw_data.items():
                if pd.isna(value):
                    raw_data[key] = None

            return {
                "symbol": symbol,
                "hgnc_id": hgnc_id,
                "disease_name": disease_name,
                "classification": classification,
                "submitter": submitter,
                "mode_of_inheritance": mode_of_inheritance,
                "submission_date": submission_date,
                "raw_data": raw_data,  # Store full record with NaN values replaced
            }

        except Exception as e:
            logger.sync_error("Error extracting gene info from GenCC row", error_detail=str(e))
            return None

    def _calculate_evidence_score(self, classifications: list) -> float:
        """
        Calculate evidence score based on classifications.

        Args:
            classifications: List of classification strings

        Returns:
            Weighted evidence score (0.0 to 1.0)
        """
        if not classifications:
            return 0.0

        scores = []
        for classification in classifications:
            score = self.classification_weights.get(classification, 0.0)
            scores.append(score)

        # Return the maximum score (best evidence)
        return max(scores) if scores else 0.0

    def _get_source_detail(self, evidence_data: dict[str, Any]) -> str:
        """Generate GenCC-specific source detail string."""
        submission_count = evidence_data.get("submission_count", 0)
        submitter_count = len(evidence_data.get("submitters", []))
        classifications = evidence_data.get("classifications", [])

        # Add classification summary
        if classifications:
            # Get unique classifications and sort by weight
            unique_classifications = sorted(
                set(classifications),
                key=lambda c: self.classification_weights.get(c, 0),
                reverse=True,
            )
            classification_str = f" ({', '.join(unique_classifications[:2])})"  # Show top 2
        else:
            classification_str = ""

        return (
            f"{submission_count} submissions from {submitter_count} submitters{classification_str}"
        )


def get_gencc_client(**kwargs: Any) -> GenCCUnifiedSource:
    """
    Factory function for GenCC client.

    Returns:
        GenCCUnifiedSource instance
    """
    return GenCCUnifiedSource(**kwargs)
