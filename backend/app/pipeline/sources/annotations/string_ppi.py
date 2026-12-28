"""
STRING-DB Protein-Protein Interaction annotation source.

Implements PPI scoring using STRING database physical interactions,
weighted by partner kidney evidence scores and normalized to avoid hub bias.
"""

import asyncio
import math
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.cache_service import get_cache_service
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import get_logger
from app.models.gene import Gene
from app.pipeline.sources.annotations.base import BaseAnnotationSource

logger = get_logger(__name__)


class StringPPIAnnotationSource(BaseAnnotationSource):
    """
    STRING-DB Protein-Protein Interaction annotation source.

    Calculates PPI scores based on physical interaction confidence
    weighted by partner kidney evidence scores with hub bias correction.

    Algorithm:
    PPI_score(gene) = Σ(STRING_score/1000 × partner_kidney_evidence) / sqrt(degree)
    """

    source_name = "string_ppi"
    display_name = "STRING Protein Interactions"
    version = settings.STRING_VERSION

    # Configuration from settings
    cache_ttl_days = settings.STRING_CACHE_TTL_DAYS
    min_string_score = settings.STRING_MIN_SCORE

    # Data file paths
    data_dir = Path(settings.STRING_DATA_DIR)
    protein_info_file = "9606.protein.info.v12.0.txt"
    physical_links_file = "9606.protein.physical.links.v12.0.txt"

    # Download URLs for auto-download when files are missing
    protein_info_url: str = (
        "https://stringdb-downloads.org/download/protein.info.v12.0/9606.protein.info.v12.0.txt.gz"
    )
    physical_links_url: str = (
        "https://stringdb-downloads.org/download/"
        "protein.physical.links.v12.0/9606.protein.physical.links.v12.0.txt.gz"
    )

    # The rank follows other genes' scores; its change is not a change of this gene's data
    volatile_fields = BaseAnnotationSource.volatile_fields | {"ppi_percentile"}

    def __init__(self, session: Session) -> None:
        """Initialize STRING PPI annotation source."""
        super().__init__(session)

        # Cache for protein mappings and interaction data
        self._protein_to_gene: dict[str, str] | None = None
        self._gene_to_protein: dict[str, list[str]] | None = None
        self._partners: dict[str, list[tuple[str, Any]]] | None = None
        self._kidney_genes: set[str] | None = None
        self._gene_ids: dict[str, int] | None = None  # kidney gene symbol -> Gene.id
        self._gene_evidence_scores: dict[str, float] | None = None

    async def _download_string_file(self, url: str, dest_path: Path) -> None:
        """Download a STRING data file if it doesn't exist locally."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_path.exists():
            logger.sync_debug("STRING file already exists", path=str(dest_path))
            return

        logger.sync_info("Downloading STRING data file", url=url, dest=str(dest_path))
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
        timeout = httpx.Timeout(connect=30.0, read=600.0, write=30.0, pool=30.0)
        max_retries = 3
        last_error: Exception | None = None

        for attempt in range(1, max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        with open(tmp_path, "wb") as f:
                            async for chunk in response.aiter_bytes(chunk_size=65536):
                                f.write(chunk)
                tmp_path.replace(dest_path)
                logger.sync_info(
                    "STRING file downloaded",
                    path=str(dest_path),
                    size_bytes=dest_path.stat().st_size,
                )
                return
            except (httpx.TransportError, httpx.HTTPStatusError, OSError) as exc:
                last_error = exc
                if tmp_path.exists():
                    tmp_path.unlink()
                if attempt < max_retries:
                    wait = 2**attempt
                    logger.sync_warning(
                        "STRING download failed, retrying",
                        url=url,
                        attempt=attempt,
                        wait_seconds=wait,
                        error=str(exc),
                    )
                    await asyncio.sleep(wait)
                else:
                    logger.sync_error(
                        "STRING download failed after all retries",
                        url=url,
                        attempts=max_retries,
                        error=str(exc),
                    )

        raise last_error  # type: ignore[misc]

    async def ensure_data_files(self) -> None:
        """Download STRING data files if they are missing."""
        protein_gz = self.data_dir / (self.protein_info_file + ".gz")
        links_gz = self.data_dir / (self.physical_links_file + ".gz")

        protein_exists = (self.data_dir / self.protein_info_file).exists() or protein_gz.exists()
        links_exists = (self.data_dir / self.physical_links_file).exists() or links_gz.exists()

        if protein_exists and links_exists:
            return

        logger.sync_info("STRING data files missing, downloading...")
        if not protein_exists:
            await self._download_string_file(self.protein_info_url, protein_gz)
        if not links_exists:
            await self._download_string_file(self.physical_links_url, links_gz)

    async def _load_data(self) -> None:
        """Load and prepare STRING data files."""
        if self._protein_to_gene is not None:
            return  # Already loaded

        await self.ensure_data_files()
        # pandas parsing of the gzip files is CPU-bound: keep it off the event loop (#363)
        await asyncio.to_thread(self._read_data_files)

    def _read_data_files(self) -> None:
        """Parse the STRING files and index each gene's interactions (runs in a thread)."""
        logger.sync_info("Loading STRING data files", version=self.version)

        # Load protein info file
        protein_info_path = self.data_dir / self.protein_info_file
        if not protein_info_path.exists():
            # Try gzipped version
            gz_path = protein_info_path.with_suffix(".txt.gz")
            if gz_path.exists():
                logger.sync_info("Loading gzipped protein info file")
                df_info = pd.read_csv(gz_path, sep="\t", compression="gzip")
            else:
                raise FileNotFoundError(f"STRING protein info file not found: {protein_info_path}")
        else:
            df_info = pd.read_csv(protein_info_path, sep="\t")

        # Create bidirectional mappings
        df_info["protein_id"] = df_info["#string_protein_id"].str.replace("9606.", "")
        self._protein_to_gene = dict(
            zip(df_info["protein_id"], df_info["preferred_name"], strict=False)
        )
        self._gene_to_protein = {}
        for protein, gene in self._protein_to_gene.items():
            if gene not in self._gene_to_protein:
                self._gene_to_protein[gene] = []
            self._gene_to_protein[gene].append(protein)

        logger.sync_info(f"Loaded {len(self._protein_to_gene)} protein mappings")

        # Load physical links file
        physical_links_path = self.data_dir / self.physical_links_file
        if not physical_links_path.exists():
            # Try gzipped version
            gz_path = physical_links_path.with_suffix(".txt.gz")
            if gz_path.exists():
                logger.sync_info("Loading gzipped physical links file")
                df_links = pd.read_csv(gz_path, sep=" ", compression="gzip")
            else:
                raise FileNotFoundError(
                    f"STRING physical links file not found: {physical_links_path}"
                )
        else:
            df_links = pd.read_csv(physical_links_path, sep=" ")

        # Clean protein IDs
        df_links["protein1"] = df_links["protein1"].str.replace("9606.", "")
        df_links["protein2"] = df_links["protein2"].str.replace("9606.", "")

        # Filter by minimum score
        df_links = df_links[df_links["combined_score"] >= self.min_string_score]

        # Map proteins to gene symbols
        df_links["gene1"] = df_links["protein1"].map(self._protein_to_gene)
        df_links["gene2"] = df_links["protein2"].map(self._protein_to_gene)

        # Remove rows where mapping failed
        df_links = df_links.dropna(subset=["gene1", "gene2"])

        # Each gene's (partner, score) rows in file order: one lookup per gene instead of a
        # full-table scan per gene (~127 s for 5k genes on the event loop, #363)
        partners: dict[str, list[tuple[str, Any]]] = {}
        for gene1, gene2, score in zip(
            df_links["gene1"], df_links["gene2"], df_links["combined_score"], strict=True
        ):
            partners.setdefault(gene1, []).append((gene2, score))
            if gene2 != gene1:
                partners.setdefault(gene2, []).append((gene1, score))
        self._partners = partners
        logger.sync_info(f"Loaded {len(df_links)} interactions above threshold")

    async def _load_kidney_genes(self) -> None:
        """Load kidney genes and their evidence scores from database."""
        if self._kidney_genes is not None:
            return

        result = self.session.execute(
            text("""
            SELECT gene_id, approved_symbol, percentage_score
            FROM gene_scores
            WHERE percentage_score > 0
        """)
        )

        gene_ids = {}
        evidence_scores = {}

        for gene_id, symbol, score in result:
            gene_ids[symbol] = gene_id
            evidence_scores[symbol] = float(score)

        # Commit to close the read transaction — prevents idle-in-transaction
        # timeout during the long PPI computation that follows.
        self.session.commit()

        self._kidney_genes = set(gene_ids)
        self._gene_ids = gene_ids
        self._gene_evidence_scores = evidence_scores

        logger.sync_info(f"Loaded {len(self._kidney_genes)} kidney genes with evidence scores")

    async def fetch_annotation(self, gene: Gene) -> dict[str, Any] | None:
        """
        Fetch STRING PPI annotation for a single gene.

        Note: This method is not efficient for individual genes.
        Use fetch_batch for better performance.
        """
        # Load data if not already loaded
        await self._load_data()
        await self._load_kidney_genes()

        # Process single gene
        batch_results = await self.fetch_batch([gene])
        return batch_results.get(gene.id)

    async def fetch_batch(self, genes: list[Gene]) -> dict[int, dict[str, Any]]:
        """
        Fetch annotations for multiple genes.

        ``ppi_percentile`` is left null here: it ranks a gene against all stored scores, so
        sync_percentiles() fills it in once the scores are written.
        """
        # Load data if not already loaded
        await self._load_data()
        await self._load_kidney_genes()

        # After loading, these are guaranteed to be set
        if (
            self._kidney_genes is None
            or self._partners is None
            or self._gene_evidence_scores is None
            or self._gene_ids is None
        ):
            raise RuntimeError("Data should be loaded at this point")

        logger.sync_info(f"Processing {len(genes)} genes for PPI scores")

        results: dict[int, dict[str, Any]] = {}
        raw_scores: dict[int, float] = {}
        self.no_data_gene_ids = self.no_data_gene_ids | {
            g.id for g in genes if g.approved_symbol not in self._kidney_genes
        }

        for gene in genes:
            gene_symbol = gene.approved_symbol

            # Skip if not a kidney gene
            if gene_symbol not in self._kidney_genes:
                continue

            # This gene's interactions with kidney-gene partners
            gene_interactions = [
                (partner, score)
                for partner, score in self._partners.get(gene_symbol, ())
                if partner in self._kidney_genes
            ]

            if not gene_interactions:
                # No kidney gene interactions
                raw_scores[gene.id] = 0
                results[gene.id] = self._format_annotation(gene_symbol, 0, 0, 0, [])
                continue

            # Aggregate interactions by partner gene (handling multiple isoforms)
            partner_interactions: dict[str, dict[str, Any]] = {}

            for partner, string_score in gene_interactions:
                # _gene_evidence_scores is guaranteed to be loaded at this point (checked above)
                partner_evidence = self._gene_evidence_scores.get(partner, 0)

                # If we already have this partner, keep the highest scoring interaction
                if partner in partner_interactions:
                    if string_score > partner_interactions[partner]["string_score"]:
                        partner_interactions[partner] = {
                            "partner_symbol": partner,
                            "partner_gene_id": self._gene_ids[partner],
                            "string_score": string_score,
                            "partner_evidence": round(partner_evidence, 1),
                            "weighted_score": round((string_score / 1000) * partner_evidence, 2),
                        }
                else:
                    partner_interactions[partner] = {
                        "partner_symbol": partner,
                        "partner_gene_id": self._gene_ids[partner],
                        "string_score": string_score,
                        "partner_evidence": round(partner_evidence, 1),
                        "weighted_score": round((string_score / 1000) * partner_evidence, 2),
                    }

            # Convert to list and calculate total weighted sum
            interaction_details = list(partner_interactions.values())
            weighted_sum = sum(i["weighted_score"] for i in interaction_details)

            # Calculate degree (number of UNIQUE kidney gene partners)
            degree = len(partner_interactions)

            # Apply hub bias correction
            if degree > 0:
                raw_score = weighted_sum / math.sqrt(degree)
            else:
                raw_score = 0

            raw_scores[gene.id] = raw_score

            # Store every kidney partner >= STRING_MIN_SCORE so the network matches STRING
            interaction_details.sort(key=lambda x: x["string_score"], reverse=True)

            # Create summary statistics
            summary = {
                "total_interactions": degree,
                "raw_sum": round(sum(i["string_score"] for i in interaction_details), 2),
                "weighted_sum": round(weighted_sum, 2),
                "avg_string_score": round(
                    sum(i["string_score"] for i in interaction_details) / degree
                    if degree > 0
                    else 0,
                    2,
                ),
                "strong_interactions": len(
                    [i for i in interaction_details if i["string_score"] > 800]
                ),
            }

            results[gene.id] = {
                "ppi_score": round(raw_score, 2),
                "ppi_percentile": None,
                "ppi_degree": degree,
                "interactions": interaction_details,
                "summary": summary,
            }

        logger.sync_info(
            f"Calculated PPI scores for {len(results)} genes",
            zero_score_genes=len([1 for s in raw_scores.values() if s == 0]),
        )

        return results

    def _format_annotation(
        self, gene_symbol: str, score: float, percentile: float, degree: int, interactions: list
    ) -> dict[str, Any]:
        """Format annotation data for storage."""
        return {
            "ppi_score": round(score, 2),
            "ppi_percentile": None
            if percentile == 0
            else round(percentile, 3),  # Use None for no data
            "ppi_degree": degree,
            "interactions": interactions,
            "summary": {
                "total_interactions": degree,
                "raw_sum": 0,
                "weighted_sum": 0,
                "avg_string_score": 0,
                "strong_interactions": 0,
            },
        }

    def get_default_config(self) -> dict[str, Any]:
        """Get default configuration for this source."""
        config = super().get_default_config()
        config.update(
            {
                "min_string_score": self.min_string_score,
                "data_version": self.version,
                "data_dir": str(self.data_dir),
            }
        )
        return config

    async def validate_data_files(self) -> bool:
        """Validate that required data files exist."""
        protein_info_path = self.data_dir / self.protein_info_file
        physical_links_path = self.data_dir / self.physical_links_file

        # Check for either regular or gzipped versions
        protein_info_exists = (
            protein_info_path.exists() or protein_info_path.with_suffix(".txt.gz").exists()
        )

        physical_links_exists = (
            physical_links_path.exists() or physical_links_path.with_suffix(".txt.gz").exists()
        )

        if not protein_info_exists:
            logger.sync_error(f"Protein info file not found: {protein_info_path}")
            return False

        if not physical_links_exists:
            logger.sync_error(f"Physical links file not found: {physical_links_path}")
            return False

        return True

    def sync_percentiles(self) -> int:
        """Set every stored ``ppi_percentile`` from the scores stored now; return rows changed.

        Percentiles rank all genes against each other, so they can only be right once the
        scores are written, and one new score can move other genes. Genes without a score keep
        null. Scale and rounding: PERCENT_RANK 0-1 with 3 decimals, a lone gene gets 0.5.

        Runs in a worker thread on its own session: the pipeline's heartbeat may commit the
        caller's session meanwhile. Scores must be committed before the call.
        """
        statement = text("""
                WITH ranked AS (
                    SELECT gene_id,
                           CASE WHEN COUNT(*) OVER () = 1 THEN 0.5 ELSE percentile_rank END AS rank
                    FROM string_ppi_percentiles
                ),
                target AS (
                    SELECT ga.id,
                           COALESCE(
                               to_jsonb(CAST(ROUND(ranked.rank * 1000) / 1000 AS numeric(4, 3))),
                               'null'::jsonb
                           ) AS percentile
                    FROM gene_annotations ga
                    LEFT JOIN ranked ON ranked.gene_id = ga.gene_id
                    WHERE ga.source = :source
                )
                UPDATE gene_annotations ga
                SET annotations = jsonb_set(ga.annotations, '{ppi_percentile}', target.percentile)
                FROM target
                WHERE ga.id = target.id
                  AND ga.annotations->'ppi_percentile' IS DISTINCT FROM target.percentile
            """)
        with SessionLocal() as db:
            result = db.execute(statement, {"source": self.source_name})
            db.commit()
        changed = int(result.rowcount)  # type: ignore[attr-defined]
        logger.sync_info("STRING PPI percentiles synchronised with scores", rows_changed=changed)
        return changed

    def finalize_batch(self) -> None:
        """Rank the scores this run just wrote."""
        self.sync_percentiles()

    async def update_gene(self, gene: Gene) -> bool:
        """Update one gene, then re-rank: its score also moves other genes' percentiles."""
        updated = await super().update_gene(gene)
        if updated and not self.batch_mode:
            await asyncio.to_thread(self.sync_percentiles)
            await get_cache_service(self.session).clear_namespace("annotations")
        return updated

    async def recalculate_global_percentiles(self) -> int:
        """Re-rank the stored percentiles and refresh the cached map; return the gene count.

        Raises when the stored values could not be updated.
        """
        from app.core.percentile_service import PercentileService

        await asyncio.to_thread(self.sync_percentiles)
        with SessionLocal() as db:  # this query runs in a worker thread too
            percentiles = await PercentileService(db).calculate_global_percentiles(
                "string_ppi",
                "ppi_score",
                force=True,  # Force recalculation after batch
            )
        if not percentiles:
            logger.sync_warning("No percentiles calculated - may need to check view")
        return len(percentiles)
