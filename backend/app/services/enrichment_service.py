"""
Enrichment Service

Provides functional enrichment analysis for gene clusters.
Supports HPO, GO, and KEGG enrichment using Fisher's exact test and GSEApy.

CRITICAL DESIGN PATTERNS:
- Thread-safe: Session passed per-call
- Timeout protection: GSEApy calls have 120s timeout
- Rate limiting: 2s minimum interval between Enrichr API calls; excess requests get a 429
- No DB connection is held while waiting for Enrichr or an ontology download
- Reuses: HPO infrastructure, singleton thread pool
"""

import asyncio
import functools
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, cast

import numpy as np
import pandas as pd
from scipy.stats import hypergeom
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from statsmodels.stats.multitest import fdrcorrection
from urllib3.util.retry import Retry
from urllib3.util.timeout import Timeout

from app.core.cache_service import get_cache_service
from app.core.database import get_thread_pool_executor
from app.core.datasource_config import get_config, get_source_parameter
from app.core.exceptions import RateLimitExceededError
from app.core.hpo.terms import HPOTerms
from app.core.logging import get_logger
from app.models.gene import Gene
from app.pipeline.sources.annotations.hpo import (
    ClinicalGroupClassifier,
    download_pinned_hp_json,
    load_hpo_ontology,
)

logger = get_logger(__name__)

# Cleared with the network_analysis namespace after every successful source update
HPO_TERM_GENES_CACHE_KEY = "hpo_kidney_term_genes:true_path"
TERM_NAME_CONCURRENCY = 10
ENRICHR_RETRY_AFTER_SECONDS = 30

# Lazy import of gseapy (not always needed)
try:
    import gseapy as gp

    GSEAPY_AVAILABLE = True
except ImportError:
    GSEAPY_AVAILABLE = False
    logger.sync_warning("GSEApy not available - GO/KEGG enrichment disabled")


_ENRICHR_GO_TERM = re.compile(r"^(?P<name>.+) \((?P<id>GO:\d{7})\)$")


def split_enrichr_term(term: str) -> tuple[str, str]:
    """Enrichr GO terms read "Name (GO:0000000)"; return (id, name). Other libraries
    (e.g. KEGG) carry no ID, so the term doubles as its ID."""
    match = _ENRICHR_GO_TERM.match(term)
    return (match["id"], match["name"]) if match else (term, term)


def fisher_greater(tables: list[tuple[int, int, int, int]]) -> list[float]:
    """p-values of scipy.stats.fisher_exact([[a, b], [c, d]], alternative="greater") per table.

    Same formula on arrays, P(at most b cluster genes lack the term); one call per term took
    about 9x longer.
    """
    if not tables:
        return []
    a, b, c, d = np.array(tables, dtype=np.int64).T
    return [float(p) for p in hypergeom.cdf(b, a + b + c + d, a + b, b + d)]


class EnrichrError(RuntimeError):
    """Raised when the upstream Enrichr API fails."""


class EnrichrTimeoutError(EnrichrError, TimeoutError):
    """Raised when the upstream Enrichr API times out."""


class _DeadlineTimeout(Timeout):
    """(connect, read) timeout, cut to the time left; urllib3 clones it for every attempt."""

    def __init__(self, deadline: float, connect: float, read: float) -> None:
        super().__init__(connect=connect, read=read)
        self.deadline = deadline
        self.limits = (connect, read)

    def clone(self) -> Timeout:
        remaining = max(self.deadline - time.monotonic(), 0.001)
        connect, read = self.limits
        return Timeout(connect=min(connect, remaining), read=min(read, remaining))


class _DeadlineRetry(Retry):
    """gseapy.utils.retry's policy, but never retrying (or waiting) past the caller's deadline."""

    deadline: float = float("inf")

    @classmethod
    def until(cls, deadline: float) -> "_DeadlineRetry":
        retry = cls(
            total=5,
            backoff_factor=1,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=None,
            respect_retry_after_header=False,
        )
        retry.deadline = deadline
        return retry

    def new(self, **kw: Any) -> "_DeadlineRetry":
        retry = super().new(**kw)
        retry.deadline = self.deadline
        return retry

    def get_backoff_time(self) -> float:
        return min(super().get_backoff_time(), max(self.deadline - time.monotonic(), 0))

    def increment(self, *args: Any, **kwargs: Any) -> "_DeadlineRetry":
        if time.monotonic() >= self.deadline:
            raise EnrichrTimeoutError("Enrichr did not answer in time")
        return super().increment(*args, **kwargs)


class EnrichmentService:
    """
    Service for functional enrichment analysis of gene clusters.

    Features:
    - HPO term enrichment (Fisher's exact test)
    - GO/KEGG enrichment (via GSEApy)
    - FDR correction (Benjamini-Hochberg)
    - Rate limiting for Enrichr API
    """

    def __init__(self) -> None:
        """
        Initialize enrichment service.

        IMPORTANT: Session NOT stored - passed per-call for thread safety.
        """
        enrichment = get_config().enrichment
        hpo_config, go_config = enrichment.get("hpo", {}), enrichment.get("go", {})
        self.hpo_client = HPOTerms()
        self._executor = get_thread_pool_executor()
        # Terms with fewer annotated genes in the tested universe are not tested (gene-set size)
        self.min_term_genes: int = hpo_config.get("min_term_genes", 2)
        # Pinned HPO is_a graph + kidney subtree, loaded once per process for true-path
        self._ontology: tuple[ClinicalGroupClassifier, frozenset[str]] | None = None
        self._ontology_lock = asyncio.Lock()
        self._term_names: dict[str, str] = {}

        # Enrichr calls get their own pool: a timed-out call must not occupy the shared DB pool
        self._enrichr_executor = ThreadPoolExecutor(
            max_workers=go_config.get("max_concurrent_requests", 1),
            thread_name_prefix="enrichr",
        )
        # Unfinished Enrichr calls -> deadline; a call whose request timed out stays until its
        # thread really ends
        self._enrichr_jobs: dict[Future[Any], float] = {}
        # Running plus waiting: more would only time out in the queue (a call takes ~5-10 s)
        self._enrichr_max_pending: int = go_config.get("max_pending_requests", 5)
        # Rate limiting for GSEApy/Enrichr API (prevents IP blocking)
        self._last_enrichr_call: float = 0.0
        self._enrichr_min_interval: float = go_config.get("min_request_interval", 2.0)
        self._enrichr_lock = threading.Lock()

    async def enrich_hpo_terms(
        self,
        cluster_genes: list[int],
        session: Session,
        background_genes: list[int] | None = None,
        fdr_threshold: float = 0.05,
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """
        Perform HPO term enrichment using Fisher's exact test.

        The tested universe is every gene with a kidney HPO annotation, intersected with
        ``background_genes`` when given. Cluster genes outside it (unannotated,
        not in the background, or unknown) are not tested and are returned as excluded.

        Args:
            cluster_genes: Gene IDs in cluster to test for enrichment
            session: Database session (passed per-call)
            background_genes: Background gene IDs (default: all kidney HPO-annotated genes)
            fdr_threshold: FDR cutoff for significance (default: 0.05)

        Returns:
            (results, excluded cluster gene IDs), results being
            [
                {
                    "term_id": "HP:0000107",
                    "term_name": "Renal cyst",
                    "p_value": 1.2e-12,
                    "fdr": 2.3e-10,
                    "gene_count": 14,
                    "cluster_size": 17,
                    "background_count": 80,
                    "genes": ["WT1", "PAX2", ...],
                    "enrichment_score": 8.5,
                    "odds_ratio": 12.3
                },
                ...
            ]
        """
        id_to_symbol = await run_in_threadpool(self._gene_symbols, cluster_genes, session)
        if not id_to_symbol:
            await logger.warning("No valid genes found in cluster")
            return [], sorted(set(cluster_genes))

        per_community, excluded = await self._run_hpo_tests(
            [cluster_genes], id_to_symbol, session, background_genes
        )
        results = per_community[0]
        if not results:
            await logger.info("No HPO terms enriched in cluster")
            return [], excluded[0]

        self._apply_bh(results)
        results = self._filter_and_sort(results, fdr_threshold)
        await self._fill_term_names(results)

        await logger.info(
            "HPO enrichment complete",
            significant_terms=len(results),
            cluster_size=len(id_to_symbol),
            fdr_threshold=fdr_threshold,
        )

        return results, excluded[0]

    async def enrich_hpo_terms_batch(
        self,
        communities: list[list[int]],
        session: Session,
        fdr_threshold: float = 0.05,
        background_genes: list[int] | None = None,
    ) -> tuple[list[list[dict[str, Any]]], int, list[list[int]]]:
        """
        HPO enrichment for several communities with one Benjamini-Hochberg
        correction pooled over all community x term pairs with at least one
        overlapping community gene, the same family as the single-community
        test, not every possible pair (#332).

        Returns (results per community in submitted order, pooled test count,
        excluded gene IDs per community; universe as in enrich_hpo_terms).
        """
        id_to_symbol = await run_in_threadpool(
            self._gene_symbols, [g for c in communities for g in c], session
        )
        per_community, excluded = await self._run_hpo_tests(
            communities, id_to_symbol, session, background_genes
        )
        pooled = [r for results in per_community for r in results]
        if pooled:
            self._apply_bh(pooled)  # mutates the shared result dicts

        significant = [self._filter_and_sort(r, fdr_threshold) for r in per_community]
        await self._fill_term_names([r for results in significant for r in results])
        return significant, len(pooled), excluded

    @staticmethod
    def _gene_symbols(gene_ids: list[int], session: Session) -> dict[int, str]:
        rows = session.query(Gene.id, Gene.approved_symbol).filter(Gene.id.in_(gene_ids)).all()
        symbols = {row.id: row.approved_symbol for row in rows}
        # Read-only: ending the transaction returns the connection to the pool, because what
        # follows waits on external services (an idle transaction is killed after 30 s)
        session.commit()
        return symbols

    async def _run_hpo_tests(
        self,
        communities: list[list[int]],
        id_to_symbol: dict[int, str],
        session: Session,
        background_genes: list[int] | None = None,
    ) -> tuple[list[list[dict[str, Any]]], list[list[int]]]:
        """
        Fisher tests per community (raw p only), run off the event loop.

        All four contingency counts come from one universe (#289): kidney HPO-annotated
        genes, intersected with background_genes when given. Returns
        (results per community, excluded cluster gene IDs per community).
        """
        hpo_term_to_genes = await self._get_hpo_annotations(session)
        if not hpo_term_to_genes:
            await logger.warning("No HPO annotations found in database")
            return [[] for _ in communities], [sorted(set(c)) for c in communities]

        universe: set[str] = set().union(*hpo_term_to_genes.values())
        if background_genes is not None:
            background = await run_in_threadpool(self._gene_symbols, background_genes, session)
            universe &= set(background.values())
        term_to_genes = {
            t: in_universe
            for t, g in hpo_term_to_genes.items()
            if len(in_universe := g & universe) >= self.min_term_genes
        }
        await logger.info(
            "HPO enrichment background",
            communities=len(communities),
            background_size=len(universe),
            custom_background=background_genes is not None,
            hpo_terms=len(term_to_genes),
        )

        symbol_sets = [
            {id_to_symbol[g] for g in c if id_to_symbol.get(g) in universe} for c in communities
        ]
        excluded = [
            sorted({g for g in c if id_to_symbol.get(g) not in universe}) for c in communities
        ]
        loop = asyncio.get_event_loop()
        per_community = await loop.run_in_executor(
            self._executor,
            lambda: [
                self._hpo_fisher_tests(symbols, term_to_genes, len(universe))
                for symbols in symbol_sets
            ],
        )
        return per_community, excluded

    @staticmethod
    def _hpo_fisher_tests(
        cluster_symbols: set[str], hpo_term_to_genes: dict[str, set], total_background: int
    ) -> list[dict[str, Any]]:
        """One-sided Fisher's exact test per HPO term with any cluster overlap (raw p only)."""
        results: list[dict[str, Any]] = []
        tables: list[tuple[int, int, int, int]] = []

        for term_id, term_genes in hpo_term_to_genes.items():
            # Contingency table for Fisher's exact test
            # [[a, b], [c, d]]
            # a = cluster genes with term
            # b = cluster genes without term
            # c = background genes with term (excluding cluster)
            # d = background genes without term (excluding cluster)

            overlap = cluster_symbols & term_genes
            a = len(overlap)
            b = len(cluster_symbols) - a
            c = len(term_genes) - a
            d = total_background - len(cluster_symbols) - c

            if a == 0:
                continue  # No overlap - skip
            if min(b, c, d) < 0:  # cluster or term not within the universe (#289)
                raise ValueError(f"Invalid contingency table for {term_id}: {[[a, b], [c, d]]}")

            # Sample odds ratio, finite for JSON serialization
            if c + d == 0 or b + d == 0:  # cluster or term is the whole universe: undefined
                odds_ratio = 0.0
            elif b == 0 or c == 0:  # infinite, e.g. all cluster genes have the term
                odds_ratio = 1000.0
            else:
                odds_ratio = a * d / (b * c)

            tables.append((a, b, c, d))
            results.append(
                {
                    "term_id": term_id,
                    "term_name": None,  # Will be filled later
                    "p_value": None,  # Set below for all terms at once
                    "gene_count": a,
                    "cluster_size": len(cluster_symbols),
                    "background_count": len(term_genes),
                    "genes": sorted(overlap),
                    "odds_ratio": odds_ratio,
                }
            )

        for result, p_value in zip(results, fisher_greater(tables), strict=True):
            result["p_value"] = p_value

        return results

    @staticmethod
    def _apply_bh(results: list[dict[str, Any]]) -> None:
        """Benjamini-Hochberg over exactly these results."""
        _, fdr_values = fdrcorrection([r["p_value"] for r in results])

        for i, result in enumerate(results):
            fdr_val = float(fdr_values[i])
            result["fdr"] = fdr_val
            result["enrichment_score"] = -np.log10(fdr_val) if fdr_val > 0 else 100.0

    async def _fill_term_names(self, results: list[dict[str, Any]]) -> None:
        """Term names from the pinned ontology loaded for propagation (_get_hpo_annotations);
        the HPO API only for IDs missing from it (call after filtering: significant rows only)."""
        semaphore = asyncio.Semaphore(TERM_NAME_CONCURRENCY)

        async def fill(result: dict[str, Any]) -> None:
            hpo_term_id = str(result["term_id"])
            if hpo_term_id in self._term_names:
                result["term_name"] = self._term_names[hpo_term_id]
                return
            try:
                async with semaphore:
                    term = await self.hpo_client.get_term(hpo_term_id)
                result["term_name"] = term.name if term else hpo_term_id
            except Exception as e:
                await logger.debug(f"Failed to get HPO term name: {e}", term_id=hpo_term_id)
                result["term_name"] = hpo_term_id

        await asyncio.gather(*(fill(r) for r in results))

    @staticmethod
    def _filter_and_sort(
        results: list[dict[str, Any]], fdr_threshold: float
    ) -> list[dict[str, Any]]:
        # fdr is always set as float by _apply_bh
        kept = [r for r in results if cast(float, r["fdr"]) < fdr_threshold]
        kept.sort(key=lambda x: cast(float, x["fdr"]))
        return kept

    def _refuse_if_enrichr_busy(self) -> None:
        """429 instead of queueing behind calls that would not finish in time. An overdue call is
        one whose own request already timed out while its thread still occupies the worker."""
        now = time.monotonic()
        deadlines = list(self._enrichr_jobs.values())
        if len(deadlines) >= self._enrichr_max_pending or any(d <= now for d in deadlines):
            logger.sync_warning("Enrichr busy, request refused", pending=len(deadlines))
            raise RateLimitExceededError("Enrichr", retry_after=ENRICHR_RETRY_AFTER_SECONDS)

    async def enrich_go_terms(
        self,
        cluster_genes: list[int],
        session: Session,
        gene_set: str = "GO_Biological_Process_2023",
        fdr_threshold: float = 0.05,
        timeout_seconds: int = 120,
        background_genes: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Perform GO/KEGG enrichment using GSEApy with timeout and rate limiting.

        Args:
            cluster_genes: Gene IDs in cluster
            session: Database session
            gene_set: GSEApy gene set name (GO_Biological_Process_2023, KEGG_2021_Human, etc.)
            fdr_threshold: FDR cutoff
            timeout_seconds: Maximum time to wait for Enrichr API (default: 120s)
            background_genes: Background gene IDs; when given, Enrichr's background
                endpoint (speedrichr backgroundenrich) tests against them instead of the
                library's genome background, and cluster genes outside it are not tested

        Returns:
            Same format as enrich_hpo_terms

        Raises:
            EnrichrError, EnrichrTimeoutError: Enrichr failed or did not answer in time
            RateLimitExceededError: too many calls are already running or waiting
        """
        if not GSEAPY_AVAILABLE:
            await logger.error("GSEApy not installed - cannot perform GO enrichment")
            raise EnrichrError("GSEApy is not installed - GO enrichment unavailable")

        self._refuse_if_enrichr_busy()

        # Get gene symbols
        symbols = await run_in_threadpool(self._gene_symbols, cluster_genes, session)
        gene_symbols = list(symbols.values())

        background: list[str] | None = None
        if background_genes is not None:
            background_symbols = await run_in_threadpool(
                self._gene_symbols, background_genes, session
            )
            background_set = set(background_symbols.values())
            background = sorted(background_set)
            gene_symbols = [s for s in gene_symbols if s in background_set]

        if not gene_symbols:
            await logger.warning("No valid genes found in cluster")
            return []

        # Run GSEApy with timeout and rate limiting
        self._refuse_if_enrichr_busy()  # again: others may have queued during the queries
        deadline = time.monotonic() + timeout_seconds
        job = self._enrichr_executor.submit(
            self._run_gseapy_enrichr_safe,
            gene_symbols,
            gene_set,
            background,
            timeout_seconds,
            deadline,
        )
        self._enrichr_jobs[job] = deadline
        job.add_done_callback(lambda done: self._enrichr_jobs.pop(done, None))

        try:
            # On timeout this cancels a call that is still queued; a running one cannot be
            enr_result = await asyncio.wait_for(asyncio.wrap_future(job), timeout=timeout_seconds)

            if enr_result is None:
                await logger.warning("GSEApy enrichment returned None (API failure)")
                raise EnrichrError("Enrichr API returned no result")

        except asyncio.TimeoutError as e:
            await logger.error(
                f"GSEApy enrichment timed out after {timeout_seconds}s",
                gene_count=len(gene_symbols),
                gene_set=gene_set,
            )
            raise EnrichrTimeoutError(
                f"Enrichr enrichment timed out after {timeout_seconds}s"
            ) from e
        except EnrichrError:
            raise
        except Exception as e:
            await logger.error(f"GSEApy enrichment failed: {e}", gene_set=gene_set)
            raise EnrichrError(f"Enrichr enrichment failed: {e}") from e

        # Convert GSEApy results to our format
        results = []

        # gseapy leaves results as [] when no library returned hits
        if not isinstance(enr_result.results, pd.DataFrame) or enr_result.results.empty:
            await logger.info("No GO terms enriched in cluster")
            return []

        for _, row in enr_result.results.iterrows():
            if row["Adjusted P-value"] > fdr_threshold:
                continue

            gene_list = row["Genes"].split(";") if isinstance(row["Genes"], str) else []
            term_id, term_name = split_enrichr_term(row["Term"])

            # Sanitize NaN/infinite values for JSON serialization
            odds_ratio = float(row.get("Odds Ratio", 0))
            if np.isnan(odds_ratio):
                odds_ratio = 0.0
            elif np.isinf(odds_ratio):
                odds_ratio = 1000.0

            combined_score = float(row["Combined Score"])
            if np.isnan(combined_score):
                combined_score = 0.0
            elif np.isinf(combined_score):
                combined_score = 1000.0

            results.append(
                {
                    "term_id": term_id,
                    "term_name": term_name,
                    "p_value": float(row["P-value"]),
                    "fdr": float(row["Adjusted P-value"]),
                    "gene_count": len(gene_list),
                    "cluster_size": len(gene_symbols),
                    "background_count": None,  # Not provided by Enrichr
                    "genes": gene_list,
                    "enrichment_score": -np.log10(row["Adjusted P-value"])
                    if row["Adjusted P-value"] > 0
                    else 100.0,
                    "odds_ratio": odds_ratio,
                    "combined_score": combined_score,  # Enrichr-specific
                }
            )

        await logger.info(
            "GO enrichment complete",
            significant_terms=len(results),
            gene_set=gene_set,
            cluster_size=len(gene_symbols),
        )

        return results

    def _run_gseapy_enrichr_safe(
        self,
        gene_list: list[str],
        gene_set: str,
        background: list[str] | None = None,
        timeout_seconds: float = 120,
        deadline: float | None = None,
    ) -> Any:
        """
        Synchronous GSEApy call with rate limiting (runs in thread pool).

        Rate limits API calls to prevent Enrichr IP blocking.
        CRITICAL: Enrichr blocks concurrent requests from same IP.

        ``deadline`` (time.monotonic) is when the waiting request gives up; no HTTP call or
        retry starts after it, so an abandoned call frees the only worker soon.
        """
        if deadline is None:
            deadline = time.monotonic() + timeout_seconds

        # Rate limiting: Wait if called too recently
        with self._enrichr_lock:
            now = time.time()
            elapsed = now - self._last_enrichr_call

            if elapsed < self._enrichr_min_interval:
                sleep_time = self._enrichr_min_interval - elapsed
                logger.sync_debug(f"Rate limiting: sleeping {sleep_time:.2f}s before Enrichr call")
                time.sleep(sleep_time)

            self._last_enrichr_call = time.time()

        # Call GSEApy (has built-in retry=5)
        try:
            logger.sync_info(
                "Calling GSEApy Enrichr API", gene_count=len(gene_list), gene_set=gene_set
            )

            result = gp.Enrichr(
                gene_list=gene_list,
                gene_sets=gene_set,
                organism="human",
                outdir=None,  # Don't save files
                background=background,  # list -> Enrichr background API, None -> genome
            )
            # ponytail: gseapy 1.3.1 has no timeout option, so bound each HTTP call on its
            # private requests session; revisit if gseapy exposes a timeout or renames _session
            result._session.request = functools.partial(
                self._request_until,
                deadline,
                result._session.request,
                timeout=(10, timeout_seconds),
            )
            for adapter in result._session.adapters.values():
                adapter.max_retries = _DeadlineRetry.until(deadline)
            result.set_organism()
            result.run()
            return result

        except Exception as e:
            logger.sync_error(f"GSEApy API error: {e}")
            if time.monotonic() >= deadline:
                raise EnrichrTimeoutError("Enrichr did not answer in time") from e
            raise EnrichrError(f"Enrichr API error: {e}") from e

    @staticmethod
    def _request_until(
        deadline: float, request: Any, *args: Any, timeout: tuple[float, float], **kwargs: Any
    ) -> Any:
        """``request`` whose attempts, retries included, all end by the deadline."""
        if time.monotonic() >= deadline:
            raise EnrichrTimeoutError("Enrichr did not answer in time")
        return request(*args, timeout=_DeadlineTimeout(deadline, *timeout), **kwargs)

    async def _kidney_ontology(self) -> tuple[ClinicalGroupClassifier, frozenset[str]]:
        """Pinned HPO is_a graph and the configured kidney subtree (loaded once)."""
        async with self._ontology_lock:
            if self._ontology is None:
                parents, self._term_names = await asyncio.to_thread(
                    load_hpo_ontology, await download_pinned_hp_json()
                )
                ontology = ClinicalGroupClassifier(
                    parents, {}, str(get_source_parameter("HPO", "hpo_release"))
                )
                roots = get_source_parameter("HPO", "kidney_terms", [])
                kidney = frozenset().union(*(ontology.descendants(t) for t in roots))
                self._ontology = (ontology, kidney)
            return self._ontology

    @staticmethod
    def _load_direct_hpo_annotations(session: Session) -> dict[str, set[str]]:
        result = session.execute(
            text("""
            WITH hpo_genes AS (
                SELECT
                    g.approved_symbol,
                    jsonb_array_elements(ga.annotations->'kidney_phenotypes') AS phenotype
                FROM gene_annotations ga
                JOIN genes g ON ga.gene_id = g.id
                WHERE ga.source = 'hpo'
                  AND ga.annotations ? 'kidney_phenotypes'
                  AND jsonb_typeof(ga.annotations->'kidney_phenotypes') = 'array'
            )
            SELECT
                phenotype->>'id' AS hpo_term_id,
                array_agg(DISTINCT approved_symbol) AS gene_symbols
            FROM hpo_genes
            WHERE phenotype->>'id' IS NOT NULL
            GROUP BY phenotype->>'id'
        """)
        )
        direct = {row.hpo_term_id: set(row.gene_symbols) for row in result if row.gene_symbols}
        session.commit()  # read-only: hand the connection back before the ontology download
        return direct

    async def _get_hpo_annotations(self, session: Session) -> dict[str, set[str]]:
        """
        Kidney HPO term -> gene symbols, closed under the true-path rule.

        A gene annotated to a term also counts for that term's is_a ancestors inside the
        kidney subtree (e.g. "Renal cortical cyst" genes count for "Renal cyst"); stored
        annotations are not changed. Cached in the network_analysis namespace, which is
        cleared after every source update. Database errors propagate.

        Returns:
            {"HP:0000107": {"WT1", "PAX2", ...}, ...}
        """
        cache = get_cache_service(session)
        cached = await cache.get(HPO_TERM_GENES_CACHE_KEY, namespace="network_analysis")
        if cached is not None:
            if not self._term_names:
                try:
                    await self._kidney_ontology()
                except Exception as e:
                    await logger.warning(
                        "Failed to load HPO ontology for cached term names", error=str(e)
                    )
            return {term: set(genes) for term, genes in cached.items()}

        direct = await run_in_threadpool(self._load_direct_hpo_annotations, session)
        if not direct:
            return {}

        ontology, kidney = await self._kidney_ontology()

        def close_under_true_path() -> dict[str, set[str]]:
            hpo_to_genes: dict[str, set[str]] = {}
            for term, genes in direct.items():
                # The term itself always counts, even if a newer release moved it out of the subtree
                for target in {term} | (ontology.ancestors(term) & kidney):
                    hpo_to_genes.setdefault(target, set()).update(genes)
            return hpo_to_genes

        hpo_to_genes = await run_in_threadpool(close_under_true_path)

        logger.sync_info(
            "Loaded HPO annotations from database",
            annotated_terms=len(direct),
            term_count=len(hpo_to_genes),
            total_genes=len(set().union(*direct.values())),
        )
        await cache.set(
            HPO_TERM_GENES_CACHE_KEY,
            {term: sorted(genes) for term, genes in hpo_to_genes.items()},
            namespace="network_analysis",
            ttl=3600,
        )
        return hpo_to_genes
