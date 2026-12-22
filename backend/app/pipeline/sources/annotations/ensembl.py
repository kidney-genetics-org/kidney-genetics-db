"""
Ensembl Annotation Source

Fetches gene structure data including exons, transcripts, and genomic coordinates
by parsing Ensembl's GTF bulk file.  Uses the MANE summary file to resolve
Ensembl transcript IDs to RefSeq NM_ accessions.

Zero REST API dependency — all data comes from two bulk files:
1. Ensembl GTF (gene structure, exons, transcripts)
2. NCBI MANE summary (Ensembl→RefSeq mapping)
"""

import asyncio
import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.gene import Gene
from app.models.gene_annotation import GeneAnnotation
from app.pipeline.sources.annotations.base import BaseAnnotationSource
from app.pipeline.sources.unified.bulk_mixin import BulkDataSourceMixin, gunzip_to_sibling

logger = get_logger(__name__)


def _parse_gtf_attributes(attr_str: str) -> tuple[dict[str, str], set[str]]:
    """Parse the GTF attribute column into key-value pairs and tags.

    GTF format: ``key "value"; key "value";``
    The ``tag`` key can appear multiple times, so tags are collected
    into a separate set.

    Args:
        attr_str: The 9th column of a GTF line.

    Returns:
        Tuple of (attributes dict, tags set).
    """
    attrs: dict[str, str] = {}
    tags: set[str] = set()
    for field in attr_str.strip().rstrip(";").split("; "):
        parts = field.split(" ", 1)
        if len(parts) != 2:
            continue
        key = parts[0]
        value = parts[1].strip('"')
        if key == "tag":
            tags.add(value)
        else:
            attrs[key] = value
    return attrs, tags


class EnsemblAnnotationSource(BulkDataSourceMixin, BaseAnnotationSource):
    """
    Ensembl gene structure annotation source.

    Parses the Ensembl GTF file for exon/intron structure, transcripts,
    and genomic coordinates.  Uses the MANE summary file for
    Ensembl→RefSeq transcript mapping.

    No REST API calls — everything comes from bulk files.
    """

    source_name = "ensembl"
    display_name = "Ensembl"
    version = "2.1"  # 2.1: loci keyed by Ensembl gene ID

    # GTF bulk file (replaces REST API)
    # Pinned release: "current_gtf" moves on and the release-numbered filename then 404s
    bulk_file_url = (
        "https://ftp.ensembl.org/pub/release-115/gtf/homo_sapiens/"
        "Homo_sapiens.GRCh38.115.chr.gtf.gz"
    )
    bulk_cache_ttl_hours = 168  # 7 days
    bulk_file_format = "gtf.gz"
    bulk_file_min_size_bytes = 80_000_000  # ~99 MB compressed expected

    # MANE summary file for Ensembl→RefSeq transcript mapping
    mane_file_url = (
        "https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/"
        "release_1.5/MANE.GRCh38.v1.5.summary.txt.gz"
    )

    # Batch size for fetch_batch (dict lookups, so can be large)
    batch_size = 1000

    # The same records as _bulk_data (symbol -> preferred locus), for every locus by gene ID
    _loci_by_gene_id: dict[str, dict[str, Any]] = {}

    def __init__(self, session: Session) -> None:
        """Initialize the Ensembl annotation source."""
        super().__init__(session)

        # Load configuration
        from app.core.datasource_config import get_annotation_config

        config = get_annotation_config("ensembl") or {}
        self.batch_size = config.get("batch_size", 1000)

        # MANE data dict (separate from _bulk_data which holds GTF data)
        self._mane_data: dict[str, dict[str, Any]] | None = None

        # Update source configuration
        if self.source_record:
            self.source_record.description = (
                "Gene structure data from Ensembl GTF - exons, transcripts, coordinates"
            )
            self.source_record.base_url = "https://ftp.ensembl.org"
            self.session.commit()

    # ------------------------------------------------------------------
    # Bulk file parsing
    # ------------------------------------------------------------------

    def parse_bulk_file(self, path: Path) -> dict[str, dict[str, Any]]:
        """Parse the Ensembl GTF file into a symbol-keyed annotation dict.

        Several loci can share a gene name (e.g. a readthrough or a pseudogene copy), so each
        Ensembl gene ID is built on its own and kept in ``_loci_by_gene_id``. The returned dict
        holds the preferred locus per name, see ``_locus_preference``.

        Streams the GTF line-by-line, collecting gene, transcript, and
        exon features.  Selects a canonical transcript per gene using:
        1. MANE_Select tag
        2. Ensembl_canonical tag
        3. Longest protein-coding transcript

        Args:
            path: Path to the decompressed GTF file.

        Returns:
            Dict keyed by gene symbol → annotation data.
        """
        # Intermediate storage during parsing
        genes: dict[str, dict[str, Any]] = {}  # gene_id → gene info
        transcripts: dict[str, dict[str, Any]] = {}  # transcript_id → transcript info
        # Compact 4-tuples (exon_id, exon_number, start, end) to cut peak RAM (~85%)
        transcript_exons: dict[str, list[tuple[str, int, int, int]]] = {}
        gene_transcripts: dict[str, list[str]] = {}  # gene_id → [transcript_ids]

        line_count = 0
        with open(path) as fh:
            for line in fh:
                if line.startswith("#"):
                    continue
                line_count += 1

                parts = line.rstrip("\n").split("\t", 8)
                if len(parts) < 9:
                    continue

                chrom, _source, feature, start, end, _score, strand, _frame, attr_str = parts
                if feature not in ("gene", "transcript", "exon"):
                    continue

                attrs, tags = _parse_gtf_attributes(attr_str)
                gene_id = attrs.get("gene_id", "")
                if gene_id.endswith("_PAR_Y"):
                    continue

                if feature == "gene":
                    gene_name = attrs.get("gene_name", "")
                    if not gene_name:
                        continue
                    genes[gene_id] = {
                        "gene_name": gene_name,
                        "chromosome": chrom,
                        "start": int(start),
                        "end": int(end),
                        "strand": "+" if strand == "+" else "-",
                        "biotype": attrs.get("gene_biotype", ""),
                    }
                elif feature == "transcript":
                    transcript_id = attrs.get("transcript_id", "")
                    if not gene_id or not transcript_id:
                        continue

                    is_mane_select = "MANE_Select" in tags
                    is_canonical = "Ensembl_canonical" in tags

                    transcripts[transcript_id] = {
                        "transcript_id": transcript_id,
                        "biotype": attrs.get("transcript_biotype", ""),
                        "start": int(start),
                        "end": int(end),
                        "display_name": attrs.get("transcript_name", ""),
                        "is_mane_select": is_mane_select,
                        "is_canonical": is_canonical,
                        "length": int(end) - int(start) + 1,
                    }

                    gene_transcripts.setdefault(gene_id, []).append(transcript_id)

                elif feature == "exon":
                    transcript_id = attrs.get("transcript_id", "")
                    if not transcript_id:
                        continue
                    exon_tuple = (
                        attrs.get("exon_id", ""),
                        int(attrs.get("exon_number", "0")),
                        int(start),
                        int(end),
                    )
                    if transcript_id not in transcript_exons:
                        transcript_exons[transcript_id] = []
                    transcript_exons[transcript_id].append(exon_tuple)

        logger.sync_info(
            "GTF file parsed",
            lines_processed=line_count,
            gene_count=len(genes),
            transcript_count=len(transcripts),
        )

        # Build one annotation per locus, and the preferred locus per gene symbol
        loci: dict[str, dict[str, Any]] = {}
        preferred: dict[str, tuple[tuple[bool, bool, bool, str], str]] = {}
        for gene_id, gene_info in genes.items():
            gene_name = gene_info["gene_name"]
            tx_ids = gene_transcripts.get(gene_id, [])
            if not tx_ids:
                continue

            # Select canonical transcript
            canonical_id = self._select_canonical_transcript(tx_ids, transcripts)
            if not canonical_id:
                continue

            canonical = transcripts[canonical_id]
            exons = transcript_exons.get(canonical_id, [])

            # Sort exons by genomic start; materialize dicts only for canonical transcript
            # Preserve GTF exon_number (> 0) so '-' strand numbering stays biologically accurate
            exons_sorted = sorted(exons, key=lambda e: e[2])
            is_minus = gene_info["strand"] == "-"
            n_exons = len(exons_sorted)
            exon_dicts = [
                {
                    "exon_id": exon_id,
                    "exon_number": (
                        exon_num if exon_num > 0 else (n_exons - i if is_minus else i + 1)
                    ),
                    "start": exon_start,
                    "end": exon_end,
                    "length": exon_end - exon_start + 1,
                }
                for i, (exon_id, exon_num, exon_start, exon_end) in enumerate(exons_sorted)
            ]

            gene_length = gene_info["end"] - gene_info["start"] + 1

            preference = self._locus_preference(gene_id, gene_info, canonical)
            if gene_name not in preferred or preference < preferred[gene_name][0]:
                preferred[gene_name] = (preference, gene_id)

            loci[gene_id] = {
                "gene_id": gene_id,
                "gene_symbol": gene_name,
                "display_name": gene_name,
                "description": None,
                "biotype": gene_info["biotype"],
                "chromosome": gene_info["chromosome"],
                "start": gene_info["start"],
                "end": gene_info["end"],
                "strand": gene_info["strand"],
                "gene_length": gene_length,
                "assembly": "GRCh38",
                "canonical_transcript": {
                    "transcript_id": canonical["transcript_id"],
                    "display_name": canonical["display_name"],
                    "biotype": canonical["biotype"],
                    "is_canonical": canonical["is_canonical"] or canonical["is_mane_select"],
                    "start": canonical["start"],
                    "end": canonical["end"],
                    "exon_count": len(exon_dicts),
                    "exons": exon_dicts,
                    "refseq_transcript_id": None,  # Filled in by MANE cross-reference
                },
                "transcript_count": len(tx_ids),
                "exon_count": len(exon_dicts),
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }

        self._loci_by_gene_id = loci
        logger.sync_info(
            "GTF annotation dict built",
            genes_with_annotations=len(loci),
        )
        return {name: loci[gene_id] for name, (_, gene_id) in preferred.items()}

    @staticmethod
    def _locus_preference(
        gene_id: str, gene_info: dict[str, Any], canonical: dict[str, Any]
    ) -> tuple[bool, bool, bool, str]:
        """Sort key among loci of one name: protein-coding, then MANE Select, then canonical.

        The lowest gene ID settles the rest, so the choice never depends on the file order.
        """
        return (
            gene_info["biotype"] != "protein_coding",
            not canonical["is_mane_select"],
            not canonical["is_canonical"],
            gene_id,
        )

    @staticmethod
    def _select_canonical_transcript(
        transcript_ids: list[str],
        transcripts: dict[str, dict[str, Any]],
    ) -> str | None:
        """Select the canonical transcript from a list of transcript IDs.

        Priority:
        1. MANE_Select tagged transcript
        2. Ensembl_canonical tagged transcript
        3. Longest protein-coding transcript
        4. First transcript

        Args:
            transcript_ids: List of transcript IDs for a gene.
            transcripts: Full transcript dict (transcript_id → info).

        Returns:
            The selected transcript ID, or None.
        """
        if not transcript_ids:
            return None

        # Priority 1: MANE_Select
        for tx_id in transcript_ids:
            tx = transcripts.get(tx_id)
            if tx and tx.get("is_mane_select"):
                return tx_id

        # Priority 2: Ensembl_canonical
        for tx_id in transcript_ids:
            tx = transcripts.get(tx_id)
            if tx and tx.get("is_canonical"):
                return tx_id

        # Priority 3: Longest protein-coding
        protein_coding = []
        for tx_id in transcript_ids:
            tx = transcripts.get(tx_id)
            if tx and tx.get("biotype") == "protein_coding":
                protein_coding.append((tx_id, tx.get("length", 0)))
        if protein_coding:
            return max(protein_coding, key=lambda x: x[1])[0]

        # Priority 4: First transcript
        return transcript_ids[0]

    # ------------------------------------------------------------------
    # MANE parsing
    # ------------------------------------------------------------------

    def parse_mane_file(self, path: Path) -> dict[str, dict[str, Any]]:
        """Parse the MANE summary file into an Ensembl→RefSeq mapping.

        Builds a dict keyed by *unversioned* Ensembl transcript ID (e.g.
        ``ENST00000263100``) mapping to ``{"refseq_nuc": "NM_130786.4",
        "symbol": "A1BG", "mane_status": "MANE Select"}``.

        Args:
            path: Path to the decompressed MANE summary TSV.

        Returns:
            Mapping of unversioned ENST ID → metadata dict.
        """
        data: dict[str, dict[str, Any]] = {}
        with open(path, newline="") as fh:
            reader = csv.DictReader(
                (line for line in fh if not line.startswith("#")),
                fieldnames=[
                    "NCBI_GeneID",
                    "Ensembl_Gene",
                    "HGNC_ID",
                    "symbol",
                    "name",
                    "RefSeq_nuc",
                    "RefSeq_prot",
                    "Ensembl_nuc",
                    "Ensembl_prot",
                    "MANE_status",
                    "GRCh38_chr",
                    "chr_start",
                    "chr_end",
                    "chr_strand",
                ],
                delimiter="\t",
            )
            for row in reader:
                enst_versioned = row.get("Ensembl_nuc", "")
                refseq_nuc = row.get("RefSeq_nuc", "")
                if not enst_versioned or not refseq_nuc:
                    continue
                enst_unversioned = enst_versioned.split(".")[0]
                data[enst_unversioned] = {
                    "refseq_nuc": refseq_nuc,
                    "symbol": row.get("symbol", ""),
                    "mane_status": row.get("MANE_status", ""),
                    "ensembl_nuc_versioned": enst_versioned,
                }
        logger.sync_info(
            "Parsed MANE summary file",
            transcript_count=len(data),
            path=str(path),
        )
        return data

    # ------------------------------------------------------------------
    # Bulk data loading (two files)
    # ------------------------------------------------------------------

    async def ensure_bulk_data_loaded(self, force: bool = False) -> None:
        """Download, decompress, parse, and cache both bulk files.

        Loads:
        1. Ensembl GTF → ``self._bulk_data`` (gene structure, keyed by symbol)
        2. MANE summary → ``self._mane_data`` (RefSeq mapping, keyed by ENST)

        Then cross-references: for each gene's canonical transcript, looks
        up RefSeq ID from the MANE data.

        Args:
            force: Force re-download and re-parse.
        """
        if self._bulk_data is not None and self._mane_data is not None and not force:
            return
        if self._bulk_load_error is not None and not force:
            raise self._bulk_load_error  # fail once per run, not once per gene
        try:
            await self._load_gtf_and_mane(force)
        except Exception as e:
            self._bulk_load_error = e
            raise

    async def _load_gtf_and_mane(self, force: bool) -> None:
        # 1. Download and parse GTF (use streaming — file is ~99 MB compressed)
        saved_url = self.bulk_file_url
        gtf_path = await self.download_bulk_file_streaming(force=force)

        # Decompress and parse off the event loop (~2 GB peak) so the API stays responsive (#363)
        gtf_parse_path = await asyncio.to_thread(gunzip_to_sibling, gtf_path, force)
        self._bulk_data = await asyncio.to_thread(self.parse_bulk_file, gtf_parse_path)
        logger.sync_info(
            "GTF bulk data loaded",
            gene_count=len(self._bulk_data),
        )

        # 2. Download and parse MANE summary
        self.bulk_file_url = self.mane_file_url
        # Temporarily override format for MANE file
        saved_format = self.bulk_file_format
        self.bulk_file_format = "txt.gz"
        saved_min_size = self.bulk_file_min_size_bytes
        self.bulk_file_min_size_bytes = 0  # MANE file is much smaller

        try:
            mane_path = await self.download_bulk_file(force=force)

            mane_parse_path = await asyncio.to_thread(gunzip_to_sibling, mane_path, force)
            self._mane_data = await asyncio.to_thread(self.parse_mane_file, mane_parse_path)
        finally:
            # Restore original URL and format
            self.bulk_file_url = saved_url
            self.bulk_file_format = saved_format
            self.bulk_file_min_size_bytes = saved_min_size

        logger.sync_info(
            "MANE bulk data loaded",
            transcript_count=len(self._mane_data),
        )

        # 3. Cross-reference: attach RefSeq IDs to canonical transcripts
        refseq_matches = 0
        for annotation in self._loci_by_gene_id.values():
            canonical = annotation.get("canonical_transcript")
            if not canonical:
                continue
            transcript_id = canonical.get("transcript_id", "")
            enst_unversioned = transcript_id.split(".")[0]
            mane_entry = self._mane_data.get(enst_unversioned)
            if mane_entry:
                canonical["refseq_transcript_id"] = mane_entry["refseq_nuc"]
                refseq_matches += 1

        logger.sync_info(
            "Cross-referenced GTF with MANE",
            total_genes=len(self._loci_by_gene_id),
            refseq_matches=refseq_matches,
        )

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _is_valid_annotation(self, annotation_data: dict) -> bool:
        """Validate Ensembl annotation data."""
        if not super()._is_valid_annotation(annotation_data):
            return False

        required_fields = ["gene_id", "gene_symbol"]
        has_required = all(field in annotation_data for field in required_fields)

        if has_required and "canonical_transcript" in annotation_data:
            transcript: dict[str, Any] = annotation_data["canonical_transcript"]
            exon_count: int = int(transcript.get("exon_count", 0))
            return exon_count > 0

        return bool(has_required)

    # ------------------------------------------------------------------
    # Fetch methods (pure dict lookups, no API calls)
    # ------------------------------------------------------------------

    def _hgnc_ensembl_ids(self, genes: list[Gene]) -> dict[int, str]:
        """The Ensembl gene ID that HGNC gives for each gene, where we have its annotation."""
        rows = (
            self.session.query(
                GeneAnnotation.gene_id, GeneAnnotation.annotations["ensembl_gene_id"].astext
            )
            .filter(
                GeneAnnotation.source == "hgnc", GeneAnnotation.gene_id.in_([g.id for g in genes])
            )
            .all()
        )
        self._release_transaction()
        return {gene_id: ensembl_id for gene_id, ensembl_id in rows if ensembl_id}

    def _find_locus(self, gene: Gene, ensembl_ids: dict[int, str]) -> dict[str, Any] | None:
        """The locus HGNC names for the gene, else the preferred locus of its symbol."""
        by_id = self._loci_by_gene_id.get(ensembl_ids.get(gene.id, ""))
        return by_id or self.lookup_gene(gene.approved_symbol)

    async def fetch_annotation(self, gene: Gene) -> dict[str, Any] | None:
        """Fetch Ensembl annotation for a single gene via GTF lookup.

        Args:
            gene: Gene object to fetch annotations for.

        Returns:
            Dictionary with annotation data or None if not found.
        """
        await self.ensure_bulk_data_loaded()

        annotation = self._find_locus(gene, self._hgnc_ensembl_ids([gene]))
        if not annotation:
            logger.sync_debug(
                "Gene not found in GTF data",
                gene_symbol=gene.approved_symbol,
            )
            return None

        logger.sync_debug(
            "Found Ensembl annotation from GTF",
            gene_symbol=gene.approved_symbol,
            gene_id=annotation.get("gene_id"),
            exon_count=annotation.get("exon_count"),
        )
        return annotation

    async def fetch_batch(self, genes: list[Gene]) -> dict[int, dict[str, Any]]:
        """Fetch annotations for multiple genes via GTF dict lookups.

        Args:
            genes: List of Gene objects.

        Returns:
            Dictionary mapping gene IDs to annotation data.
        """
        if not genes:
            return {}

        await self.ensure_bulk_data_loaded()

        ensembl_ids = self._hgnc_ensembl_ids(genes)
        results: dict[int, dict[str, Any]] = {}
        for gene in genes:
            annotation = self._find_locus(gene, ensembl_ids)
            if annotation:
                results[gene.id] = annotation

        logger.sync_info(
            "Batch fetch completed (GTF lookup)",
            requested=len(genes),
            successful=len(results),
        )
        return results
