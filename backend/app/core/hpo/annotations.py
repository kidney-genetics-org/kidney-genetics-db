"""
HPO phenotype annotation operations for genes and diseases.
"""

import asyncio
from collections.abc import Callable

import httpx

from app.core.hpo.base import HPOAPIBase
from app.core.hpo.models import TermAnnotations
from app.core.logging import get_logger

logger = get_logger(__name__)


class HPOAnnotations(HPOAPIBase):
    """Phenotype annotation operations for terms, genes, and diseases."""

    async def get_term_annotations(self, hpo_id: str) -> TermAnnotations | None:
        """
        Get all annotations for an HPO term.

        Returns genes, diseases, and medical actions associated with the term.

        Args:
            hpo_id: HPO term ID (e.g., "HP:0000113")

        Returns:
            TermAnnotations object or None if not found
        """
        try:
            response = await self._get(
                f"network/annotation/{hpo_id}",
                cache_key=f"annotations:{hpo_id}",
                ttl=self.ttl_annotations,
            )

            if response:
                return TermAnnotations(**response)

            return None
        except httpx.HTTPStatusError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            logger.sync_error("Failed to get annotations for HPO term", hpo_id=hpo_id, error=str(e))
            raise
        except Exception as e:
            logger.sync_error("Failed to get annotations for HPO term", hpo_id=hpo_id, error=str(e))
            raise

    async def batch_get_annotations(
        self,
        hpo_ids: list[str],
        batch_size: int = 3,
        delay: float = 1.0,
        check_paused: Callable[[], None] | None = None,
    ) -> dict[str, TermAnnotations]:
        """
        Efficiently fetch annotations for multiple HPO terms.

        Uses concurrent requests with batching to avoid overwhelming the API.

        Args:
            hpo_ids: List of HPO term IDs
            batch_size: Number of concurrent requests per batch
            delay: Delay between batches in seconds
            check_paused: Called before each batch; raises to stop a paused run

        Returns:
            Dictionary mapping HPO IDs to their annotations
        """
        results: dict[str, TermAnnotations] = {}
        failures: list[tuple[str, BaseException]] = []
        total = len(hpo_ids)

        for i in range(0, total, batch_size):
            if check_paused:
                check_paused()
            batch = hpo_ids[i : i + batch_size]
            batch_num = i // batch_size + 1
            total_batches = (total + batch_size - 1) // batch_size

            logger.sync_info(
                "Processing batch of HPO terms",
                batch_num=batch_num,
                total_batches=total_batches,
                batch_size=len(batch),
            )

            # Create tasks for this batch
            tasks = [self.get_term_annotations(hpo_id) for hpo_id in batch]

            # Execute batch concurrently
            batch_results = await asyncio.gather(*tasks, return_exceptions=True)

            # Process results
            for hpo_id, result in zip(batch, batch_results, strict=False):
                if isinstance(result, BaseException):
                    logger.sync_warning(
                        "Failed to get annotations for HPO term", hpo_id=hpo_id, error=str(result)
                    )
                    failures.append((hpo_id, result))
                elif result is not None:
                    results[hpo_id] = result

            # Add delay between batches to be respectful to the API
            if i + batch_size < total:
                await asyncio.sleep(delay)

        if failures:
            failed_ids = [hpo_id for hpo_id, _ in failures]
            raise RuntimeError(
                f"Failed to fetch HPO annotations for {len(failures)}/{total} terms: "
                f"{failed_ids[:5]}"
            )

        logger.sync_info(
            "Successfully fetched annotations for terms",
            success_count=len(results),
            total_count=total,
        )
        return results
