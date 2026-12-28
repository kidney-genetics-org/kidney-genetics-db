"""
HPO term operations and hierarchy traversal.
"""

from app.core.hpo.base import HPOAPIBase
from app.core.hpo.models import HPOTerm
from app.core.logging import get_logger

logger = get_logger(__name__)


class HPOTerms(HPOAPIBase):
    """HPO term operations and hierarchy traversal."""

    async def get_term(self, hpo_id: str) -> HPOTerm | None:
        """
        Get detailed information about an HPO term.

        Args:
            hpo_id: HPO term ID (e.g., "HP:0000001")

        Returns:
            HPOTerm object or None if not found
        """
        try:
            response = await self._get(
                f"hp/terms/{hpo_id}",
                cache_key=f"term:{hpo_id}",
                ttl=self.ttl_stable,  # Terms are stable
            )

            if response:
                # Parse the response into our model
                return HPOTerm(
                    id=hpo_id,
                    name=response.get("name", ""),
                    definition=response.get("definition"),
                    synonyms=response.get("synonyms", []),
                    is_obsolete=response.get("isObsolete", False),
                    replaced_by=response.get("replacedBy"),
                    children=[c.get("id") for c in response.get("children", []) if c.get("id")],
                    parents=[p.get("id") for p in response.get("parents", []) if p.get("id")],
                )

        except Exception as e:
            logger.sync_error("Failed to get HPO term", hpo_id=hpo_id, error=str(e))

        return None

    async def get_descendants(
        self, hpo_id: str, max_depth: int = 10, include_self: bool = True
    ) -> set[str]:
        """
        Get all descendant terms using optimal strategy.

        First tries the descendants endpoint (single call), then falls back
        to recursive children traversal if needed.

        Args:
            hpo_id: HPO term ID
            max_depth: Maximum recursion depth
            include_self: Whether to include the original term

        Returns:
            Set of HPO term IDs including descendants
        """
        descendants = set()
        if include_self:
            descendants.add(hpo_id)

        # Try direct descendants endpoint first (most efficient)
        try:
            logger.sync_info("Trying descendants endpoint for HPO term", hpo_id=hpo_id)
            response = await self._get(
                f"hp/terms/{hpo_id}/descendants",
                cache_key=f"descendants:{hpo_id}",
                ttl=self.ttl_stable,
            )

            if isinstance(response, list):
                for item in response:
                    desc_id = item.get("id") if isinstance(item, dict) else item
                    if desc_id:
                        descendants.add(desc_id)

                logger.sync_info(
                    "Got descendants from API", hpo_id=hpo_id, descendant_count=len(descendants)
                )
                return descendants

        except Exception as e:
            logger.sync_debug(
                "Descendants endpoint not available for HPO term", hpo_id=hpo_id, error=str(e)
            )

        # Fallback to recursive approach
        logger.sync_info("Using recursive approach for HPO term", hpo_id=hpo_id)
        descendants.update(await self._get_descendants_recursive(hpo_id, max_depth))

        logger.sync_info(
            "Total descendants for HPO term", hpo_id=hpo_id, total_count=len(descendants)
        )
        return descendants

    async def get_descendant_names(self, hpo_id: str) -> dict[str, str]:
        """Names of the descendants of a term, from the same cached response as get_descendants."""
        try:
            response = await self._get(
                f"hp/terms/{hpo_id}/descendants",
                cache_key=f"descendants:{hpo_id}",
                ttl=self.ttl_stable,
            )
        except Exception as e:
            logger.sync_debug("Descendant names unavailable", hpo_id=hpo_id, error=str(e))
            return {}
        if not isinstance(response, list):
            return {}
        return {
            item["id"]: item["name"]
            for item in response
            if isinstance(item, dict) and item.get("id") and item.get("name")
        }

    async def _get_descendants_recursive(self, hpo_id: str, max_depth: int) -> set[str]:
        """
        Recursively collect descendants via children endpoint.

        Args:
            hpo_id: HPO term ID
            max_depth: Maximum recursion depth

        Returns:
            Set of descendant HPO term IDs
        """
        descendants = set()
        visited = set()

        async def collect_children(term_id: str, depth: int) -> None:
            """Recursive helper to collect children."""
            if depth >= max_depth or term_id in visited:
                return

            visited.add(term_id)

            # No try/except: a failed lookup must fail the caller, not shrink the set (#365)
            response = await self._get(
                f"hp/terms/{term_id}/children",
                cache_key=f"children:{term_id}",
                ttl=self.ttl_stable,
            )

            if isinstance(response, list):
                for child in response:
                    child_id = child.get("id") if isinstance(child, dict) else child
                    if child_id and child_id not in descendants:
                        descendants.add(child_id)
                        # Recursively get children of children
                        await collect_children(child_id, depth + 1)

        # Start recursive collection
        await collect_children(hpo_id, 0)

        return descendants
