"""
Unified HPO (Human Phenotype Ontology) data source implementation.

This module replaces the previous HPO implementations with a single,
async-first implementation using the unified data source architecture.

Persistence: HPO data is stored in two places by two pipelines (#254).
- GeneEvidence (source_name "HPO"): written by this unified source during ingestion.
  evidence_data holds hpo_terms ({id, name}), evidence_score and last_updated;
  it is the gene's HPO evidence record used for evidence scoring.
- gene_annotations (source "hpo"): written by the annotation pipeline
  (app.pipeline.sources.annotations.hpo) for every gene. annotations holds all
  phenotypes, diseases, kidney_phenotypes and classification (clinical_group,
  onset_group, syndromic_assessment). Gene pages, the network view and
  /hpo-classifications read is_syndromic from here; it is the only
  syndromic_assessment (#421 dropped the unread copy from the evidence).
"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.datasource_config import get_source_cache_ttl, get_source_parameter
from app.core.logging import get_logger
from app.pipeline.sources.unified.base import UnifiedDataSource

if TYPE_CHECKING:
    from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)


class HPOUnifiedSource(UnifiedDataSource):
    """
    Unified HPO client with intelligent caching and async processing.

    Features:
    - Async-first design with batch processing
    - Kidney phenotype hierarchy traversal
    - Gene-disease associations via HPO API
    - Inheritance pattern extraction
    - OMIM disease information integration
    """

    @property
    def source_name(self) -> str:
        return "HPO"

    @property
    def namespace(self) -> str:
        return "hpo"

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize HPO client with phenotype ontology capabilities."""
        super().__init__(cache_service, http_client, db_session, **kwargs)

        # HPO configuration from centralized config
        self.api_url = get_source_parameter("HPO", "api_url", "https://ontology.jax.org/api")
        self.browser_url = get_source_parameter("HPO", "browser_url", "https://hpo.jax.org")

        # Root kidney phenotype term
        self.kidney_root_term = get_source_parameter("HPO", "kidney_root_term", "HP:0010935")

        # Additional kidney-related root terms
        self.kidney_terms = get_source_parameter(
            "HPO",
            "kidney_terms",
            [
                "HP:0010935",  # Abnormality of upper urinary tract
                "HP:0000077",  # Abnormality of the kidney
                "HP:0012210",  # Abnormal renal morphology
                "HP:0000079",  # Abnormality of the urinary system
            ],
        )

        # Processing settings
        self.max_depth = get_source_parameter("HPO", "max_depth", 10)
        self.batch_size = get_source_parameter("HPO", "batch_size", 5)
        self.request_delay = get_source_parameter("HPO", "request_delay", 0.2)

        logger.sync_info("HPOUnifiedSource initialized", root_term=self.kidney_root_term)

    def _get_default_ttl(self) -> int:
        """Get default TTL for HPO data."""
        return get_source_cache_ttl("HPO")

    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> dict[str, Any]:
        """
        Fetch kidney-related phenotypes and associated genes from HPO.

        Returns:
            Dictionary with phenotypes and gene associations
        """
        logger.sync_info("Fetching HPO data for kidney phenotypes")

        # Use the modular HPO pipeline
        from app.core.hpo.pipeline import HPOPipeline

        pipeline = HPOPipeline(self.cache_service, self.http_client)

        # Process kidney phenotypes and get gene associations
        gene_evidence_map = await pipeline.process_kidney_phenotypes(
            check_paused=lambda: self._raise_if_paused(tracker)
        )

        return {
            "gene_evidence": gene_evidence_map,
            "root_term": self.kidney_root_term,
            "fetch_date": datetime.now(timezone.utc).isoformat(),
        }

    async def process_data(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        """
        Process HPO data into structured gene information.

        Args:
            raw_data: Raw data with gene evidence

        Returns:
            Dictionary mapping gene symbols to aggregated data
        """
        if not raw_data or "gene_evidence" not in raw_data:
            return {}

        gene_evidence_map = raw_data["gene_evidence"]
        gene_data_map = {}

        logger.sync_info("Processing HPO data", gene_count=len(gene_evidence_map))

        for gene_symbol, evidence_data in gene_evidence_map.items():
            # Clean and validate gene symbol
            if not gene_symbol or len(gene_symbol) < 2:
                continue

            gene_data_map[gene_symbol] = {
                "hpo_terms": evidence_data.get("hpo_terms", []),
                "evidence_score": self._calculate_hpo_score(evidence_data),
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }

        logger.sync_info(
            "HPO processing complete",
            genes_processed=len(gene_data_map),
            description="genes with kidney phenotypes",
        )

        return gene_data_map

    def _calculate_hpo_score(self, evidence_data: dict[str, Any]) -> float:
        """
        Calculate evidence score based on HPO data.

        Uses a monotonic 0-100 logarithmic curve over HPO term count.

        Args:
            evidence_data: Evidence data for a gene

        Returns:
            Calculated score (0-100)
        """
        import math

        hpo_count = len(evidence_data.get("hpo_terms", []))
        if hpo_count <= 0:
            return 0.0
        return round(min(100.0, 100.0 * math.log1p(hpo_count) / math.log1p(50)), 2)

    def is_kidney_related(self, record: dict[str, Any]) -> bool:
        """
        Check if a gene record is kidney-related.

        Always returns True as we pre-filter with kidney phenotypes.
        """
        return True

    def _get_source_detail(self, evidence_data: dict[str, Any]) -> str:
        """
        Generate source detail string for evidence.

        Args:
            evidence_data: Evidence data

        Returns:
            Source detail string
        """
        hpo_count = len(evidence_data.get("hpo_terms", []))

        return f"HPO: {hpo_count} phenotypes"
