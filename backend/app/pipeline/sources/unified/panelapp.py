"""
Unified PanelApp data source implementation.

This module replaces the previous implementations (panelapp.py, panelapp_cached.py)
with a single, async-first implementation using the unified data source architecture.
"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy.orm import Session

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.datasource_config import get_source_parameter, matches_kidney_keyword
from app.core.logging import get_logger
from app.pipeline.sources.unified.base import UnifiedDataSource

if TYPE_CHECKING:
    from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)


class PanelAppUnifiedSource(UnifiedDataSource):
    """
    Unified PanelApp client with intelligent caching and async processing.

    Features:
    - Multi-region support (UK and Australia)
    - Async-first design with batch processing
    - Persistent caching with automatic refresh
    - Kidney-specific panel filtering
    - High-confidence gene filtering (green list)
    """

    @property
    def source_name(self) -> str:
        return "PanelApp"

    @property
    def namespace(self) -> str:
        return "panelapp"

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
        regions: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize PanelApp client with multi-region support."""
        super().__init__(cache_service, http_client, db_session, **kwargs)

        # PanelApp endpoints from datasource config
        self.uk_base_url = get_source_parameter(
            "PanelApp", "uk_api_url", "https://panelapp.genomicsengland.co.uk/api/v1"
        )
        self.au_base_url = get_source_parameter(
            "PanelApp", "au_api_url", "https://panelapp-aus.org/api/v1"
        )

        # Regions to fetch from
        self.regions = regions or ["UK", "Australia"]

        # Kidney-related search terms from config
        self.kidney_keywords = get_source_parameter(
            "PanelApp",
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

        # Confidence levels (green list)
        self.green_confidence_levels = ["3", "4", "green"]

        logger.sync_info("PanelAppUnifiedSource initialized", regions=self.regions)

    def _get_default_ttl(self) -> int:
        """Get default TTL for PanelApp data."""
        return cast(int, get_source_parameter("PanelApp", "cache_ttl", 21600))

    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> dict[str, Any]:
        """
        Fetch all kidney-related panels from configured regions.

        Returns:
            Dictionary with panels from each region
        """
        all_data = {}

        for region in self.regions:
            logger.sync_info("Fetching PanelApp data", region=region)

            if region == "UK":
                base_url = self.uk_base_url
            elif region == "Australia":
                base_url = self.au_base_url
            else:
                logger.sync_warning("Unknown region", region=region)
                continue

            # Fetch panels for this region
            panels = await self._fetch_region_panels(base_url, region, tracker)
            all_data[region] = panels

            logger.sync_info("Fetched panels", panel_count=len(panels), region=region)

        return all_data

    async def _fetch_region_panels(
        self, base_url: str, region: str, tracker: "ProgressTracker | None" = None
    ) -> list[dict[str, Any]]:
        """
        Fetch all kidney-related panels from a specific region.

        Args:
            base_url: API base URL for the region
            region: Region name for caching
            tracker: Progress tracker, checked for a pause before every request

        Returns:
            List of panel data with genes
        """

        async def _fetch_panels() -> list[dict[str, Any]]:
            """Internal function to fetch panels."""
            all_panels: list[dict[str, Any]] = []

            if self.http_client is None:
                raise RuntimeError("HTTP client not initialized")

            # Search for panels with each keyword. Errors propagate: a partial panel list
            # must not be cached or let a full refresh prune evidence (#366).
            for keyword in self.kidney_keywords:
                url: str | None = f"{base_url}/panels/"
                params: dict[str, Any] | None = {"name": keyword, "format": "json"}

                while url:
                    self._raise_if_paused(tracker)
                    response = await self.http_client.get(url, params=params, timeout=30)
                    response.raise_for_status()
                    data = response.json()

                    if "results" in data:
                        for panel in data["results"]:
                            if self._is_kidney_related_panel(panel):
                                all_panels.append(panel)

                    url = data.get("next")
                    params = None  # next URL already carries query parameters

            # Deduplicate panels by ID
            seen_ids: set[Any] = set()
            unique_panels: list[dict[str, Any]] = []

            for panel in all_panels:
                panel_id = panel.get("id")
                if panel_id and panel_id not in seen_ids:
                    seen_ids.add(panel_id)
                    self._raise_if_paused(tracker)

                    # Fetch detailed panel data with genes
                    unique_panels.append(await self._fetch_panel_details(base_url, panel_id))

            return unique_panels

        # Use unified caching
        cache_key = f"panels:{region}"
        panels = await self.fetch_with_cache(
            cache_key=cache_key, fetch_func=_fetch_panels, ttl=self.cache_ttl
        )

        return panels or []

    async def _fetch_panel_details(self, base_url: str, panel_id: str) -> dict[str, Any]:
        """Fetch detailed panel information including genes; HTTP errors propagate."""
        if self.http_client is None:
            raise RuntimeError("HTTP client not initialized")

        response = await self.http_client.get(
            f"{base_url}/panels/{panel_id}/", params={"format": "json"}, timeout=30
        )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def process_data(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        """
        Process panel data into structured gene information.

        Args:
            raw_data: Dictionary with panels from each region

        Returns:
            Dictionary mapping gene symbols to aggregated data
        """
        gene_data_map = {}
        total_panels = 0
        total_genes = 0

        for region, panels in raw_data.items():
            logger.sync_info("Processing panels", panel_count=len(panels), region=region)

            for panel in panels:
                total_panels += 1
                panel_info = {
                    "id": panel.get("id"),
                    "name": panel.get("name"),
                    "version": panel.get("version"),
                    "region": region,
                }

                # Process genes in panel
                if "genes" in panel:
                    for gene in panel["genes"]:
                        # Only include high-confidence genes
                        confidence = str(gene.get("confidence_level", ""))
                        if confidence not in self.green_confidence_levels:
                            continue

                        gene_data = gene.get("gene_data", {})
                        symbol = gene_data.get("gene_symbol")

                        if not symbol:
                            continue

                        total_genes += 1

                        # Initialize gene entry if new
                        if symbol not in gene_data_map:
                            gene_data_map[symbol] = {
                                "hgnc_id": gene_data.get("hgnc_id"),
                                "panels": [],
                                "regions": set(),
                                "phenotypes": set(),
                                "modes_of_inheritance": set(),
                                "evidence_levels": set(),
                            }

                        # Add panel information
                        gene_data_map[symbol]["panels"].append(panel_info)
                        gene_data_map[symbol]["regions"].add(region)
                        gene_data_map[symbol]["evidence_levels"].add(confidence)

                        # Add phenotypes
                        phenotypes = gene.get("phenotypes") or []
                        for phenotype in phenotypes:
                            if phenotype:
                                gene_data_map[symbol]["phenotypes"].add(phenotype)

                        # Add mode of inheritance
                        moi = gene.get("mode_of_inheritance")
                        if moi:
                            gene_data_map[symbol]["modes_of_inheritance"].add(moi)

        # Convert sets to lists for JSON serialization
        for _symbol, data in gene_data_map.items():
            data["regions"] = list(data["regions"])
            data["phenotypes"] = list(data["phenotypes"])
            data["modes_of_inheritance"] = list(data["modes_of_inheritance"])
            data["evidence_levels"] = list(data["evidence_levels"])
            data["panel_count"] = len(data["panels"])
            data["last_updated"] = datetime.now(timezone.utc).isoformat()

        logger.sync_info(
            "PanelApp processing complete",
            total_panels=total_panels,
            total_gene_entries=total_genes,
            unique_genes=len(gene_data_map),
        )

        return gene_data_map

    def is_kidney_related(self, record: dict[str, Any]) -> bool:
        """
        Check if a gene record is kidney-related.

        Always returns True as we pre-filter panels.
        """
        return True

    def _is_kidney_related_panel(self, panel: dict) -> bool:
        """
        Check if a panel is kidney-related based on name and description.

        Simply checks if any kidney keyword appears in the panel name or description.
        We already searched for these panels using kidney keywords, so they should
        be kidney-related.

        Args:
            panel: Panel data

        Returns:
            True if panel is kidney-related
        """
        name = (panel.get("name") or "").lower()
        description = (panel.get("description") or "").lower()
        combined_text = f"{name} {description}"

        # Match against configured kidney keywords using word-boundary rules
        return matches_kidney_keyword(combined_text, self.kidney_keywords)

    def _get_source_detail(self, evidence_data: dict[str, Any]) -> str:
        """
        Generate source detail string for evidence.

        Args:
            evidence_data: Evidence data

        Returns:
            Source detail string
        """
        panel_count = evidence_data.get("panel_count", 0)
        regions = evidence_data.get("regions", [])

        if regions:
            region_str = ", ".join(regions)
            return f"PanelApp ({region_str}): {panel_count} panels"

        return f"PanelApp: {panel_count} panels"
