"""
Main HPO data processing pipeline for kidney phenotypes.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from app.core.cache_service import CacheService
from app.core.cached_http_client import CachedHttpClient
from app.core.config import settings
from app.core.datasource_config import get_source_parameter
from app.core.hpo.annotations import HPOAnnotations
from app.core.hpo.terms import HPOTerms
from app.core.logging import get_logger
from app.core.progress_tracker import ProgressTracker

logger = get_logger(__name__)


class HPOPipeline:
    """Main HPO data processing pipeline for kidney/urinary phenotypes."""

    # Default root term for kidney/urinary phenotypes
    KIDNEY_ROOT_TERM = "HP:0010935"  # Abnormality of the upper urinary tract

    def __init__(
        self, cache_service: CacheService | None = None, http_client: CachedHttpClient | None = None
    ):
        """
        Initialize the HPO pipeline.

        Args:
            cache_service: Cache service for data persistence
            http_client: HTTP client with caching capabilities
        """
        self.terms = HPOTerms(cache_service, http_client)
        self.annotations = HPOAnnotations(cache_service, http_client)

        # Configuration
        self.root_term = getattr(settings, "HPO_KIDNEY_ROOT_TERM", self.KIDNEY_ROOT_TERM)
        self.max_depth = getattr(settings, "HPO_MAX_DEPTH", 10)
        self.batch_size = getattr(settings, "HPO_BATCH_SIZE", 10)

    async def process_kidney_phenotypes(
        self,
        tracker: ProgressTracker | None = None,
        check_paused: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """
        Main pipeline for processing kidney/urinary phenotypes.

        Process flow:
        1. Get descendants of HP:0010935 (Abnormality of the upper urinary tract)
        2. Fetch annotations for all descendant terms
        3. Aggregate gene evidence with HPO terms

        Args:
            tracker: Progress tracker for status updates
            check_paused: Called before each annotation batch; raises to stop a paused run

        Returns:
            Dictionary of gene evidence with structure:
            {
                "gene_symbol": {
                    "entrez_id": int,
                    "hpo_terms": [{"id": str, "name": str | None}]
                }
            }
        """
        if tracker:
            tracker.update(operation="Fetching kidney/urinary HPO terms...")

        # Step 1: Get all relevant HPO terms
        logger.sync_info("Getting descendants of HPO root term", root_term=self.root_term)
        descendants = await self.terms.get_descendants(
            self.root_term, max_depth=self.max_depth, include_self=True
        )

        logger.sync_info("Found kidney-related HPO terms", term_count=len(descendants))

        if not descendants:
            logger.sync_error(
                "No descendant terms found - API may be unavailable", root_term=self.root_term
            )
            return {}

        if tracker:
            tracker.update(operation=f"Found {len(descendants)} kidney-related HPO terms")

        # Step 2: Batch fetch annotations for all terms
        if tracker:
            tracker.update(operation="Fetching gene-disease associations...")

        annotations_map = await self.annotations.batch_get_annotations(
            list(descendants),
            batch_size=self.batch_size,
            delay=get_source_parameter("HPO", "request_delay", 0.2),
            check_paused=check_paused,
        )

        logger.sync_info("Fetched annotations for terms", annotation_count=len(annotations_map))
        if annotations_map:
            first_term = list(annotations_map.keys())[0]
            first_annotation = annotations_map[first_term]
            logger.sync_info(
                "Example annotation for first term",
                first_term=first_term,
                gene_count=len(first_annotation.genes) if first_annotation else 0,
            )

        # Step 3: Aggregate gene evidence
        gene_evidence: dict[str, Any] = {}

        total_terms = len(annotations_map)
        processed = 0

        for hpo_id, term_annotations in annotations_map.items():
            processed += 1

            if tracker:
                tracker.update(
                    current_item=processed,
                    total_items=total_terms,
                    operation=f"Processing {hpo_id}",
                )

            # Process genes from this HPO term
            for gene in term_annotations.genes:
                gene_symbol = gene.name

                # Initialize gene entry if new
                if gene_symbol not in gene_evidence:
                    gene_evidence[gene_symbol] = {
                        "entrez_id": gene.entrez_id,
                        "hpo_terms": set(),
                    }

                # Add HPO term
                gene_evidence[gene_symbol]["hpo_terms"].add(hpo_id)

        # Step 4: Attach term names from the ontology (#421) and convert sets to lists
        # The descendants response already holds the names; look up only the rest (e.g. the root)
        names: dict[str, str | None] = dict(await self.terms.get_descendant_names(self.root_term))
        missing = sorted({t for g in gene_evidence.values() for t in g["hpo_terms"]} - names.keys())
        for i in range(0, len(missing), self.batch_size):
            batch = missing[i : i + self.batch_size]
            terms = await asyncio.gather(*(self.terms.get_term(t) for t in batch))
            names.update(
                (t, term.name if term and term.name else None)
                for t, term in zip(batch, terms, strict=True)
            )
        unnamed = [t for t in missing if not names.get(t)]
        if unnamed:
            logger.sync_warning("HPO terms stored without a name", count=len(unnamed))
        for gene_data in gene_evidence.values():
            gene_data["hpo_terms"] = [
                {"id": t, "name": names.get(t)} for t in sorted(gene_data["hpo_terms"])
            ]

        logger.sync_info("Processed genes with kidney phenotypes", gene_count=len(gene_evidence))

        if tracker:
            tracker.update(
                operation=f"Completed: {len(gene_evidence)} genes with kidney phenotypes"
            )

        return gene_evidence
