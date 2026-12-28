"""
Per-domain rate limiter for outgoing HTTP requests.

Uses aiolimiter (leaky bucket) to space out requests to each domain. It limits the
rate only: sources bound their own concurrency, and RetryableHTTPClient honours a 429's
Retry-After.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlparse

from aiolimiter import AsyncLimiter


class DomainLimiter:
    """Rate limiter for a single domain."""

    def __init__(self, max_rate: float = 5.0):
        self.max_rate = max_rate
        self._rate_limiter = AsyncLimiter(max_rate=max_rate, time_period=1.0)

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[None, None]:
        """Wait for a rate limit slot. Nothing is held while the body runs."""
        await self._rate_limiter.acquire()
        yield


class DomainRateLimiterRegistry:
    """
    Registry of per-domain rate limiters.

    Usage:
        registry = DomainRateLimiterRegistry(
            domain_configs={
                "rest.ensembl.org": {"max_rate": 15.0},
            },
        )
        limiter = registry.get("rest.ensembl.org")
        async with limiter.acquire():
            response = await client.get(url)
    """

    def __init__(
        self,
        domain_configs: dict[str, dict[str, Any]] | None = None,
        default_max_rate: float = 5.0,
    ):
        self._configs = domain_configs or {}
        self._default_max_rate = default_max_rate
        self._limiters: dict[str, DomainLimiter] = {}

    def get(self, domain: str) -> DomainLimiter:
        """Get or create a rate limiter for a domain."""
        if domain not in self._limiters:
            config = self._configs.get(domain, {})
            self._limiters[domain] = DomainLimiter(
                max_rate=config.get("max_rate", self._default_max_rate)
            )
        return self._limiters[domain]

    def get_for_url(self, url: str) -> DomainLimiter:
        """Extract domain from URL and return its limiter."""
        domain = urlparse(url).hostname or "unknown"
        return self.get(domain)


# Default domain rate limits for annotation sources
DEFAULT_DOMAIN_CONFIGS: dict[str, dict[str, Any]] = {
    "ontology.jax.org": {"max_rate": 2.0},
    "www.ncbi.nlm.nih.gov": {"max_rate": 3.0},
    "eutils.ncbi.nlm.nih.gov": {"max_rate": 10.0},
    "rest.ensembl.org": {"max_rate": 15.0},
    "rest.uniprot.org": {"max_rate": 5.0},
    "www.genenames.org": {"max_rate": 5.0},
    "rest.genenames.org": {"max_rate": 5.0},
    "gnomad.broadinstitute.org": {"max_rate": 1.0},  # 400 on overload (#364)
    "search.thegencc.org": {"max_rate": 10.0},
    "panelapp.genomicsengland.co.uk": {"max_rate": 5.0},
    "clinicalgenome.org": {"max_rate": 5.0},
    "string-db.org": {"max_rate": 5.0},
}

# Singleton registry — shared across all annotation sources
_registry: DomainRateLimiterRegistry | None = None


def get_domain_rate_limiter_registry() -> DomainRateLimiterRegistry:
    """Get the shared domain rate limiter registry."""
    global _registry
    if _registry is None:
        _registry = DomainRateLimiterRegistry(
            domain_configs=DEFAULT_DOMAIN_CONFIGS,
            default_max_rate=5.0,
        )
    return _registry
