"""
Unified Diagnostic Panels data source implementation.

This module provides a hybrid source that accepts file uploads for commercial
diagnostic panel data and properly aggregates evidence across multiple providers.
"""

import asyncio
import json
import re
from collections import Counter, defaultdict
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


class DiagnosticPanelsSource(HybridUploadSource):
    """
    Hybrid data source for commercial diagnostic panels.

    This source accepts file uploads (JSON, CSV, Excel) containing diagnostic
    panel information and properly aggregates data across multiple providers.

    Key features:
    - Supports multiple file formats
    - Aggregates panels and providers per gene
    - Merges evidence on re-upload (no duplicates)
    - Tracks confidence scores
    """

    @property
    def source_name(self) -> str:
        return "DiagnosticPanels"

    @property
    def namespace(self) -> str:
        return "diagnosticpanels"

    def __init__(
        self,
        cache_service: CacheService | None = None,
        http_client: CachedHttpClient | None = None,
        db_session: Session | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize diagnostic panels source."""
        super().__init__(cache_service, http_client, db_session, **kwargs)

        # Load filtering configuration
        raw_threshold = get_source_parameter("DiagnosticPanels", "min_panels", 1)
        self.min_panels = validate_threshold_config(raw_threshold, "panels", self.source_name)
        self.filtering_enabled = get_source_parameter(
            "DiagnosticPanels", "min_panels_enabled", False
        )

        logger.sync_info(
            f"{self.source_name} initialized with filtering",
            min_panels=self.min_panels,
            filtering_enabled=self.filtering_enabled,
        )

    async def fetch_raw_data(
        self, tracker: "ProgressTracker | None" = None, mode: str = "smart"
    ) -> Any:
        """
        Not used for DiagnosticPanels - use parse_uploaded_file instead.

        This source receives file uploads rather than fetching from an API.
        """
        raise NotImplementedError(
            "DiagnosticPanels source uses parse_uploaded_file() for file uploads"
        )

    async def parse_uploaded_file(
        self,
        file_content: bytes,
        file_type: str,
        provider_name: str,
        tracker: "ProgressTracker | None" = None,
    ) -> pd.DataFrame:
        """
        Parse uploaded file and return DataFrame with provider metadata.

        Note: This method has a different signature from the base class
        fetch_raw_data because diagnostic panels are uploaded rather than
        fetched from an API.

        Args:
            file_content: Raw file bytes
            file_type: File extension (json, csv, tsv, xlsx, xls)
            provider_name: Name of the diagnostic provider
            tracker: Optional progress tracker

        Returns:
            DataFrame with gene panel data
        """
        logger.sync_info(
            "DiagnosticPanels.parse_uploaded_file START",
            file_type=file_type,
            provider_name=provider_name,
            content_size=len(file_content),
        )

        try:
            logger.sync_debug(f"Parsing {file_type} file")

            if file_type == "json":
                df = self._parse_json(file_content)
            elif file_type in ["csv", "tsv"]:
                df = self._parse_csv(file_content, file_type)
            elif file_type in ["xlsx", "xls"]:
                df = await asyncio.to_thread(self._parse_excel, file_content)  # (#363)
            else:
                raise ValueError(f"Unsupported file type: {file_type}")

            logger.sync_debug(
                "File parsed successfully",
                row_count=len(df),
                column_count=len(df.columns),
                columns=list(df.columns),
            )

            # Add provider metadata to each row
            df["provider"] = provider_name

            logger.sync_info(
                "DiagnosticPanels.parse_uploaded_file COMPLETE",
                entry_count=len(df),
                provider_name=provider_name,
            )
            return df

        except Exception as e:
            logger.sync_error(
                "Failed to parse file", provider_name=provider_name, error_detail=str(e)
            )
            raise

    def _parse_json(self, content: bytes) -> pd.DataFrame:
        """Parse JSON file format (handles scraper output)."""
        data = json.loads(content)

        # Handle different JSON structures
        if isinstance(data, dict):
            if "providers" in data and "genes" not in data:
                # The literal "any list" fallback below would read the provider list as genes
                raise ValueError(
                    "Batch files with a 'providers' list are not supported; "
                    "upload one provider file at a time"
                )
            # Scraper output format
            if "genes" in data:
                gene_list = data["genes"]
            elif "data" in data:
                gene_list = data["data"]
            elif "results" in data:
                gene_list = data["results"]
            else:
                # Try to extract any list from the dict
                for _key, value in data.items():
                    if isinstance(value, list) and len(value) > 0:
                        gene_list = value
                        break
                else:
                    raise ValueError("Cannot find gene array in JSON structure")
        elif isinstance(data, list):
            gene_list = data
        else:
            raise ValueError(f"Invalid JSON structure: expected dict or list, got {type(data)}")

        return pd.DataFrame(gene_list)

    async def process_data(self, df: pd.DataFrame) -> dict[str, Any]:
        """
        Process DataFrame and aggregate panel/provider data by gene.

        Args:
            df: DataFrame with gene panel data

        Returns:
            Dictionary mapping gene symbols to aggregated evidence
        """
        logger.sync_info(
            "DiagnosticPanels.process_data START",
            row_count=len(df),
            has_provider=("provider" in df.columns),
        )

        gene_data: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "panels": set(),
                "providers": set(),
                "hgnc_ids": set(),
                "provider_panels": defaultdict(set),
            }
        )

        for idx, row in df.iterrows():
            try:
                # Extract gene symbol (handle multiple field names)
                symbol = self._extract_gene_symbol(row)
                if not symbol:
                    logger.sync_debug(f"No symbol found in row {idx}")
                    continue

                logger.sync_debug(f"Processing row {idx}", symbol=symbol)

                # Aggregate panels
                panels = self._extract_panels(row)
                gene_data[symbol]["panels"].update(panels)

                # Track provider - check for scalar value
                provider = cell_text(row.get("provider"))
                if provider:
                    gene_data[symbol]["providers"].add(provider)
                    gene_data[symbol]["provider_panels"][provider].update(panels)

                # Track HGNC ID if available - check for scalar value
                hgnc_id = cell_text(row.get("hgnc_id"))  # an empty CSV cell is NaN, not an ID
                if hgnc_id:
                    gene_data[symbol]["hgnc_ids"].add(hgnc_id)

            except Exception as e:
                logger.sync_warning("Error processing row", row_index=idx, error_detail=str(e))
                continue

        # Convert to serializable format
        result = {}
        for symbol, data in gene_data.items():
            result[symbol] = {
                "panels": sorted(data["panels"]),
                "providers": sorted(data["providers"]),
                "panel_count": len(data["panels"]),
                "provider_count": len(data["providers"]),
                "hgnc_ids": sorted(data["hgnc_ids"]),  # Keep for reference
                "provider_panels": {
                    provider: sorted(panels)
                    for provider, panels in sorted(data["provider_panels"].items())
                },
            }

        total_panels = 0
        for d in result.values():
            panels_val = d["panels"]
            if isinstance(panels_val, list):
                total_panels += len(panels_val)
        all_providers: set[str] = set()
        for d in result.values():
            providers_val = d.get("providers", [])
            if isinstance(providers_val, list):
                all_providers.update(providers_val)
        logger.sync_info(
            "DiagnosticPanels.process_data COMPLETE",
            unique_gene_count=len(result),
            total_panels=total_panels,
            total_providers=len(all_providers),
        )
        return result

    @staticmethod
    def merge_provider_panels(data: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
        """Add panels to ({provider: panels}) or remove (None) providers, then recount.

        panels, providers and their counts are derived from provider_panels. A legacy row
        (no provider_panels) keeps its unattributed panels while an unattributed provider
        remains; with exactly one such provider the panels are certainly its own.
        """
        per_provider = {k: set(v) for k, v in (data.get("provider_panels") or {}).items()}
        legacy = set(data.get("providers") or []) - set(per_provider)
        legacy_panels = set(data.get("panels") or []).difference(*per_provider.values())
        if len(legacy) == 1:
            per_provider[legacy.pop()] = legacy_panels
        for provider, panels in changes.items():
            legacy.discard(provider)
            if panels is None:
                per_provider.pop(provider, None)
            else:
                per_provider[provider] = per_provider.get(provider, set()) | set(panels)
        panels = set().union(*per_provider.values()) | (legacy_panels if legacy else set())
        providers = sorted(set(per_provider) | legacy)
        return {
            **data,
            "provider_panels": {k: sorted(v) for k, v in sorted(per_provider.items())},
            "panels": sorted(panels),
            "providers": providers,
            "panel_count": len(panels),
            "provider_count": len(providers),
        }

    @staticmethod
    def upload_provenance(
        doc: Any, provider_name: str, gene_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Per-upload provenance from the scraper JSON's top-level fields.

        Without sub_panels the panels are the distinct panel names of the uploaded genes.
        """
        doc = doc if isinstance(doc, dict) else {}
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        sub_panels = doc.get("sub_panels")
        if isinstance(sub_panels, list) and sub_panels:
            panels = [
                {"name": p.get("name"), "url": p.get("url"), "gene_count": p.get("gene_count")}
                for p in sub_panels
                if isinstance(p, dict) and p.get("name")
            ]
        else:
            counts = Counter(p for d in gene_data.values() for p in d.get("panels", []))
            panels = [
                {"name": name, "url": None, "gene_count": n} for name, n in sorted(counts.items())
            ]
        return {
            "provider_name": provider_name,
            "main_url": doc.get("main_url"),
            "scraped_at": doc.get("scraped_at"),
            "scraper_version": meta.get("scraper_version"),
            "panels": panels,
        }

    @staticmethod
    def _get_source_detail(evidence_data: dict[str, Any]) -> str:
        """Generate source detail string for diagnostic panels evidence."""
        panel_count = evidence_data.get("panel_count", 0)
        provider_count = evidence_data.get("provider_count", 0)
        providers = evidence_data.get("providers", [])

        if providers:
            provider_str = ", ".join(providers[:3])
            if len(providers) > 3:
                provider_str += f" (+{len(providers) - 3} more)"
            return f"DiagnosticPanels: {panel_count} panels from {provider_str}"

        return f"DiagnosticPanels: {panel_count} panels, {provider_count} providers"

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
        upload_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store evidence with MERGE semantics and filtering for diagnostic panels."""

        logger.sync_info(
            "DiagnosticPanels.store_evidence START",
            gene_count=len(gene_data) if gene_data else 0,
            source_detail=source_detail,
            file_hash=file_hash,
            uploaded_by=uploaded_by,
            mode=mode,
        )

        if not gene_data:
            logger.sync_warning("No gene data provided to store_evidence")
            return {"merged": 0, "created": 0, "failed": 0, "filtered": 0}

        upload_record = self._start_upload_record(
            db,
            file_hash,
            source_detail,
            original_filename,
            uploaded_by,
            {"mode": mode, **(upload_metadata or {})},
        )
        stats = {"merged": 0, "created": 0, "failed": 0, "filtered": 0}
        gene_map, existing_map = self._load_genes_and_evidence(db, list(gene_data), gene_ids)

        # Fallback provider for records without their own provider list
        current_provider = source_detail or "unknown"

        # First pass: merge data in memory
        merged_gene_data: dict[int, dict[str, Any]] = {}

        logger.sync_debug("Starting memory merge pass", total_genes=len(gene_data))

        for symbol, data in gene_data.items():
            # Per-gene providers carry provenance; source_detail may be an upload summary
            gene_providers = sorted(set(data.get("providers") or [current_provider]))
            gene_id = gene_map.get(symbol)
            if not gene_id:
                logger.sync_warning("Gene not found in database", symbol=symbol)
                stats["failed"] += 1
                continue

            # Two source symbols can resolve to one gene: merge onto the earlier one (#366)
            prev = merged_gene_data.get(gene_id)
            record = prev["record"] if prev else existing_map.get(gene_id)
            current_data = prev["data"] if prev else (record.evidence_data if record else {})
            changes = data.get("provider_panels") or dict.fromkeys(gene_providers, data["panels"])
            merged_data = self.merge_provider_panels(current_data or {}, changes)
            merged_data["hgnc_ids"] = sorted(
                set(merged_data.get("hgnc_ids") or []) | set(data.get("hgnc_ids") or [])
            )
            merged_gene_data[gene_id] = {"data": merged_data, "record": record}

        logger.sync_info(
            "Memory merge complete",
            total_genes=len(merged_gene_data),
            new_genes=sum(1 for info in merged_gene_data.values() if info["record"] is None),
        )

        # Apply filtering if enabled
        if self.filtering_enabled and self.min_panels > 1:
            self._remove_below_threshold(
                db, merged_gene_data, "provider_count", self.min_panels, "providers", stats
            )

        self._write_merged_evidence(db, merged_gene_data, stats)
        self._finish_upload_record(upload_record, len(gene_data), stats)

        logger.sync_info(
            "DiagnosticPanels.store_evidence COMPLETE",
            created=stats["created"],
            merged=stats["merged"],
            failed=stats["failed"],
            filtered=stats["filtered"],
            total_processed=stats["created"] + stats["merged"],
        )

        return stats

    def _extract_panels(self, row: pd.Series) -> set[str]:
        """Extract panel names from row."""
        panels: set[str] = set()

        if "panels" in row.index and row["panels"] is not None:
            panel_data = row["panels"]

            # Handle different panel data formats
            if isinstance(panel_data, str):
                # Panel names contain commas ("Alport syndrome, TBMN"): split on ; or | only
                panels.update(p.strip() for p in re.split(r"[;|]", panel_data) if p.strip())
            elif isinstance(panel_data, list):
                panels.update(str(p).strip() for p in panel_data if p)
            elif pd.notna(panel_data):  # Check for non-null scalar values
                panels.add(str(panel_data).strip())

        # Also check for panel_name field
        if "panel_name" in row.index and pd.notna(row["panel_name"]):
            panels.add(str(row["panel_name"]).strip())

        return panels
