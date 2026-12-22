"""
Pure utility functions for parsing ClinVar variant_summary.txt data.

All functions are stateless with no DB/session dependencies,
making them easy to test in isolation.
"""

import bisect
import re
import zlib
from typing import Any

# Pre-compiled regexes
_PROTEIN_CHANGE_RE = re.compile(r"\((p\..*?)\)")
_PROTEIN_POSITION_RE = re.compile(r"[A-Za-z]{3}(\d+)")
# Stop in the *resulting* protein: after the position, and not itself a position (Ter100Gln)
_STOP_GAIN_RE = re.compile(r"\d.*(?:Ter|\*)(?!\d)")
_STOP_LOST_RE = re.compile(r"^p\.\(?(?:[A-Z][a-z]{2}\d+_)?(?:Ter|\*)\d+(?!\d|ins)")
# Met1 replaced, deleted or unknown; p.Met1ext-5 (N-terminal extension) is not a loss
_START_LOST_RE = re.compile(r"^p\.\(?Met1(?:\?|_\S*del|del|(?!Met)[A-Z][a-z]{2}(?!ext))")
# Exact c. positions, e.g. c.-15+1G>A, c.318_320+2del, c.*123del. Uncertain breakpoints
# (c.(12+1_13-1)_(45+1_46-1)del, c.13-?_45+?del) and g./n./chr names do not match.
_CDNA_POSITION = r"([*-]?)(\d+)(?:([+-])(\d+))?"
_CDNA_RE = re.compile(
    rf"c\.{_CDNA_POSITION}(?:_{_CDNA_POSITION})?"
    r"(del[ACGT]*ins|del|dup|ins|inv|[ACGT]+>|[ACGT]*=|[ACGT]+\[)"
)
# The whole inserted sequence, e.g. ACG or A[3]. Anything longer or vaguer (AluY, CTNNNN,
# G[NC_...], AAAAA(20)) has no known length.
_INSERTED_RE = re.compile(r"([ACGT]+)(?:\[(\d+)\])?(?=\s|$|\(p\.)")

# Three-letter amino acid codes (for missense detection)
_AMINO_ACIDS_3 = {
    "Ala",
    "Arg",
    "Asn",
    "Asp",
    "Cys",
    "Gln",
    "Glu",
    "Gly",
    "His",
    "Ile",
    "Leu",
    "Lys",
    "Met",
    "Phe",
    "Pro",
    "Ser",
    "Thr",
    "Trp",
    "Tyr",
    "Val",
    "Sec",
    "Pyl",
}

# Missense pattern: p.Xxx###Yyy where Xxx and Yyy are amino acids
_MISSENSE_RE = re.compile(r"p\.([A-Z][a-z]{2})(\d+)([A-Z][a-z]{2})")

# Strict single-residue missense (Python twin of the frontend regex)
_MISSENSE_RESIDUE_RE = re.compile(r"^p\.\(?([A-Z][a-z]{2})(\d+)([A-Z][a-z]{2})\)?$")
_REFSEQ_TX_RE = re.compile(r"^(N[MR]_\d+\.\d+)")

# Detail-list fill order: categories are interleaved round-robin in this order
_CATEGORY_ORDER = (
    "pathogenic",
    "likely_pathogenic",
    "conflicting",
    "vus",
    "likely_benign",
    "benign",
    "other",
)


def parse_protein_change(name: str) -> str:
    """Extract p.Xxx###Yyy protein change from HGVS Name.

    Args:
        name: Full HGVS notation string (e.g. "NM_000297.4:c.12616C>T (p.Arg4206Trp)")

    Returns:
        Protein change string (e.g. "p.Arg4206Trp") or empty string if not found.
    """
    if not name:
        return ""
    match = _PROTEIN_CHANGE_RE.search(name)
    return match.group(1) if match else ""


def parse_protein_position(protein_change: str) -> int | None:
    """Extract numeric position from HGVS protein change notation.

    Args:
        protein_change: e.g. "p.Arg4206Trp", "p.Gly1234*", "p.Ter1234Cys"

    Returns:
        Integer position or None if cannot be parsed.
    """
    if not protein_change:
        return None
    # Strip leading "p." for matching
    cleaned = protein_change
    if cleaned.startswith("p."):
        cleaned = cleaned[2:]
    match = _PROTEIN_POSITION_RE.search(cleaned)
    if match:
        return int(match.group(1))
    return None


def _adjacent(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Whether two exonic (UTR prefix, base) positions are neighbours, so one intron apart."""
    if "*" in (first[0], second[0]) and first[0] != second[0]:
        return False  # c.50 and c.*1: the name does not say where the coding sequence ends
    a, b = (-int(base) if prefix == "-" else int(base) for prefix, base in (first, second))
    return b - a == 1 or (a, b) == (-1, 1)  # there is no c.0


def _splice_site(start: tuple[str, ...], end: tuple[str, ...]) -> str | None:
    """The canonical splice site (+1/+2 donor, -1/-2 acceptor) a c. range touches, if any.

    Positions are (UTR prefix, base, intron sign, intron offset); sign is "" inside an exon.
    """
    start_anchor, sign, offset = start[:2], start[2], start[3]
    end_anchor, end_sign, end_offset = end[:2], end[2], end[3]
    if not sign:
        return "donor" if end_sign else None  # leaves the exon through its donor site
    if sign == "+" and int(offset) <= 2:
        return "donor"
    same_intron = (start_anchor, sign) == (end_anchor, end_sign) or (
        (sign, end_sign) == ("+", "-") and _adjacent(start_anchor, end_anchor)
    )
    if not same_intron or (end_sign == "-" and int(end_offset) <= 2):
        return "acceptor"
    return None


def _consequence_from_cdna(name: str, has_protein: bool) -> tuple[str, str]:
    """(effect category, consequence label) from the exact c. notation, else other."""
    match = _CDNA_RE.search(name)
    if not match:
        return "other", "other"
    groups = [g or "" for g in match.groups()]
    start = tuple(groups[0:4])
    end = tuple(groups[4:8]) if groups[5] else start
    edit = groups[8]

    site = _splice_site(start, end)
    if site:
        return "splice_region", f"splice {site} variant"
    if start[2]:
        return "intronic", "intron variant"

    if start[0] != end[0]:  # spans the start codon (c.-5_10) or the stop codon (c.1200_*5)
        if not edit.startswith("del"):
            return "other", "other"
        return ("truncating", "start lost") if start[0] == "-" else ("other", "stop lost")
    if start[0]:
        prime = "5" if start[0] == "-" else "3"
        return "other", f"{prime} prime UTR variant"

    # Coding, without a protein change: the length decides the reading frame
    length = int(end[1]) - int(start[1]) + 1
    if has_protein or not edit.startswith(("del", "dup", "ins")):
        return "other", "other"
    if edit.endswith("ins"):
        inserted = _INSERTED_RE.match(name, match.end())
        if not inserted:
            return "other", "other"
        inserted_length = len(inserted.group(1)) * int(inserted.group(2) or 1)
        length = inserted_length - (length if edit.startswith("del") else 0)
    if length % 3:
        return "truncating", "frameshift variant"
    return "inframe", "inframe_indel"


def _classify(name: str) -> tuple[str, str]:
    """(effect category, consequence label) for a ClinVar Name."""
    protein = parse_protein_change(name)
    if protein:
        if "fs" in protein:  # before nonsense: a frameshift names its new stop (fsTer38)
            return "truncating", "frameshift variant"
        if "ext" not in protein and _STOP_GAIN_RE.search(protein):
            return "truncating", "nonsense"
        if _START_LOST_RE.search(protein):
            return "truncating", "start lost"
        if protein.endswith("="):  # includes p.Ter969=, a retained stop
            return "synonymous", "synonymous variant"
        if _STOP_LOST_RE.search(protein):
            return "other", "stop lost"
        m = _MISSENSE_RE.search(protein)
        if m and m.group(1) != m.group(3):
            return "missense", "missense variant"
        if "del" in protein or "dup" in protein or "ins" in protein:
            return "inframe", "inframe_indel"
    return _consequence_from_cdna(name, has_protein=protein not in ("", "p.?"))


def infer_effect_category(name: str) -> str:
    """Infer variant effect category from HGVS Name notation.

    Rules (in priority order):
    - p.*fs*, p.Xxx###Ter, start codon lost (p.Met1?, p.Met1Val) -> truncating
    - p.*= -> synonymous (also p.Ter###=)
    - stop codon lost (p.Ter###Xxx, extensions) -> other: the scheme has no category for it
    - p.Xxx###Yyy -> missense
    - p.*del/dup/ins -> inframe
    - exact c. range touching +1/+2/-1/-2 -> splice_region; otherwise inside an intron -> intronic
    - c.-N / c.*N (UTR) -> other: no category of its own; the consequence label names it
    - coding del/dup/ins without protein change -> inframe or truncating by length
    - anything else, including genomic and uncertain-breakpoint (whole-exon) deletions, whose
      effect the name does not state -> other

    Args:
        name: Full HGVS notation string.

    Returns:
        Effect category string.
    """
    return _classify(name or "")[0]


# Consequence label for a category when the name does not state a more specific one
_DEFAULT_CONSEQUENCES = {
    "truncating": "nonsense",
    "missense": "missense variant",
    "inframe": "inframe_indel",
    "synonymous": "synonymous variant",
    "splice_region": "splice donor variant",
    "intronic": "intron variant",
}


def infer_molecular_consequences(name: str, effect_category: str) -> list[str]:
    """Map effect_category to Sequence Ontology term labels.

    Args:
        name: HGVS notation (used for sub-typing within the category).
        effect_category: Result from infer_effect_category().

    Returns:
        List of SO term label strings.
    """
    category, consequence = _classify(name or "")
    if category == effect_category:
        return [consequence]
    return [_DEFAULT_CONSEQUENCES.get(effect_category, "other")]


def map_classification(clinical_significance: str) -> str:
    """Map ClinicalSignificance text to a normalized category.

    Args:
        clinical_significance: Raw text from ClinVar (e.g. "Pathogenic",
            "Pathogenic/Likely pathogenic", "Uncertain significance; other").

    Returns:
        Normalized category string.
    """
    if not clinical_significance:
        return "not_provided"

    sig = clinical_significance.lower().strip()

    # Handle combined classifications with "/" or ";"
    # "Pathogenic/Likely pathogenic" → pathogenic
    if "conflicting" in sig:
        return "conflicting"

    if "pathogenic" in sig:
        if "likely" in sig and "pathogenic/likely" not in sig:
            return "likely_pathogenic"
        if "benign" in sig:
            # "Pathogenic; Likely benign" or similar mixed → conflicting
            return "conflicting"
        if "likely pathogenic" == sig or (
            "likely" in sig and "pathogenic" in sig and "/" not in sig
        ):
            return "likely_pathogenic"
        return "pathogenic"

    if "benign" in sig:
        if "likely" in sig:
            return "likely_benign"
        return "benign"

    if "uncertain" in sig or "vus" in sig:
        return "vus"

    if "not provided" in sig or sig == "-" or not sig:
        return "not_provided"

    return "other"


def map_review_confidence(review_status: str, confidence_levels: dict[str, int]) -> int:
    """Map ReviewStatus text to a 0-4 star confidence level.

    Args:
        review_status: Raw ReviewStatus text from ClinVar.
        confidence_levels: Mapping of status text → star level.

    Returns:
        Integer star level (0-4).
    """
    if not review_status or review_status == "-":
        return 0
    return confidence_levels.get(review_status.lower().strip(), 0)


def format_accession(variation_id: str) -> str:
    """Format a VariationID into a ClinVar VCV accession.

    Args:
        variation_id: Numeric string (e.g. "12345").

    Returns:
        Formatted accession (e.g. "VCV000012345").
    """
    try:
        return f"VCV{int(variation_id):09d}"
    except (ValueError, TypeError):
        return f"VCV{variation_id}"


def _parse_coordinate(val: str) -> int | None:
    """A 1-based genomic coordinate; ClinVar's -1/0 and text placeholders for "none" give None."""
    try:
        position = int(val)
    except (TypeError, ValueError):
        return None
    return position if position > 0 else None


class GeneAccumulator:
    """Incrementally accumulate variant statistics for one gene.

    Memory-efficient alternative to collecting all variant dicts and then
    calling ``_aggregate_variants()``.  Detail lists (protein_variants,
    genomic_variants) are capped at *max_detail* to bound JSONB size.

    Usage::

        acc = GeneAccumulator(confidence_levels, max_detail=200)
        for variant in stream:
            acc.add_variant(variant)
        stats = acc.finalize()
    """

    __slots__ = (
        "total_count",
        "pathogenic_count",
        "likely_pathogenic_count",
        "vus_count",
        "benign_count",
        "likely_benign_count",
        "conflicting_count",
        "not_provided_count",
        "high_confidence_count",
        "variant_type_counts",
        "traits_summary",
        "molecular_consequences",
        "consequence_categories",
        "protein_variants",
        "genomic_variants",
        "protein_variants_total",
        "genomic_variants_total",
        "missense_residues",
        "_confidence_levels",
        "_max_detail",
    )

    _TRUNCATING: frozenset[str] = frozenset({"nonsense", "frameshift variant", "start lost"})
    _SPLICE: frozenset[str] = frozenset(
        {"splice donor variant", "splice acceptor variant", "splice region variant"}
    )

    def __init__(self, confidence_levels: dict[str, int], max_detail: int = 200) -> None:
        self.total_count = 0
        self.pathogenic_count = 0
        self.likely_pathogenic_count = 0
        self.vus_count = 0
        self.benign_count = 0
        self.likely_benign_count = 0
        self.conflicting_count = 0
        self.not_provided_count = 0
        self.high_confidence_count = 0
        self.variant_type_counts: dict[str, int] = {}
        self.traits_summary: dict[str, int] = {}
        self.molecular_consequences: dict[str, int] = {}
        self.consequence_categories: dict[str, int] = {
            "truncating": 0,
            "missense": 0,
            "inframe": 0,
            "splice_region": 0,
            "regulatory": 0,
            "intronic": 0,
            "synonymous": 0,
            "other": 0,
        }
        # category -> sorted [(key, output_key, detail)], each bounded to max_detail
        self.protein_variants: dict[str, list[Any]] = {}
        self.genomic_variants: dict[str, list[Any]] = {}
        self.protein_variants_total = 0
        self.genomic_variants_total = 0
        # (RefSeq transcript or "", residue, ref) -> category -> stars -> count
        self.missense_residues: dict[tuple[str, int, str], dict[str, dict[str, int]]] = {}
        self._confidence_levels = confidence_levels
        self._max_detail = max_detail

    def _keep(self, buckets: dict[str, list[Any]], detail: dict[str, Any], position: int) -> None:
        """Insert into the variant's category bucket, keeping its best *max_detail*.

        The key is a total order within a bucket, so the kept set does not
        depend on input order.
        """
        # crc32 (not salted hash()) spreads ties uniformly along the protein, reproducibly
        accession = detail["accession"]
        tail = (detail["protein_change"], detail["genomic_start"] or 0)
        key = (-detail["confidence"], zlib.crc32(accession.encode()), accession, position, *tail)
        out_key = (position, accession, *tail)
        kept = buckets.setdefault(detail["category"], [])
        if len(kept) >= self._max_detail and (not kept or key >= kept[-1][0]):
            return
        bisect.insort(kept, (key, out_key, detail), key=lambda e: e[0])
        if len(kept) > self._max_detail:
            kept.pop()

    # ------------------------------------------------------------------ #

    def add_variant(self, variant: dict[str, Any]) -> None:
        """Incorporate one parsed variant dict into running totals.

        Replicates the per-variant logic from
        ``ClinVarAnnotationSource._aggregate_variants`` so results are
        identical when consumed via ``finalize()``.
        """
        self.total_count += 1
        classification = variant["classification"].lower()

        # --- Classification counting (pathogenic / likely pathogenic) ---
        is_pathogenic = False
        # "Conflicting classifications of pathogenicity" is not pathogenic (#440)
        if "pathogenic" in classification and "conflicting" not in classification:
            is_pathogenic = True
            if "pathogenic/likely" in classification:
                self.pathogenic_count += 1
            elif "likely" in classification:
                self.likely_pathogenic_count += 1
            elif "/" not in classification:
                self.pathogenic_count += 1

        # --- Category label for detail dicts ---
        if is_pathogenic:
            if "pathogenic/likely" in classification:
                category = "pathogenic"
            elif "likely" in classification:
                category = "likely_pathogenic"
            else:
                category = "pathogenic"
        elif "benign" in classification:
            category = "likely_benign" if "likely" in classification else "benign"
        elif "uncertain" in classification or "vus" in classification:
            category = "vus"
        elif "conflicting" in classification:
            category = "conflicting"
        else:
            category = "other"

        confidence = self._confidence_levels.get(variant.get("review_status", ""), 0)
        mol_consequences = variant.get("molecular_consequences", [])

        # --- Effect category from molecular consequences ---
        effect_category = "other"
        for conseq in mol_consequences:
            conseq_lower = conseq.lower()
            if conseq_lower in self._TRUNCATING:
                effect_category = "truncating"
                break
            elif conseq_lower in self._SPLICE or "splice" in conseq_lower:
                if effect_category not in ("truncating",):
                    effect_category = "splice_region"
            elif "missense" in conseq_lower:
                if effect_category not in ("truncating", "splice_region"):
                    effect_category = "missense"
            elif "inframe" in conseq_lower:
                if effect_category not in ("truncating", "splice_region", "missense"):
                    effect_category = "inframe"
            elif "synonymous" in conseq_lower:
                if effect_category == "other":
                    effect_category = "synonymous"

        # --- Missense residue counts (uncapped) ---
        protein_change = variant.get("protein_change", "")
        position = parse_protein_position(protein_change)
        if any("missense variant" == c.lower() for c in mol_consequences):
            m = _MISSENSE_RESIDUE_RE.match(protein_change)
            if m and m.group(1) != m.group(3) and m.group(3) in _AMINO_ACIDS_3:
                # Residue numbers follow the variant's own RefSeq transcript, which differs
                # between a gene's variants (PPARG: NM_138711 matches no UniProt isoform).
                tx = _REFSEQ_TX_RE.match(variant.get("cdna_change") or variant.get("title") or "")
                key = (tx.group(1) if tx else "", int(m.group(2)), m.group(1))
                by_star = self.missense_residues.setdefault(key, {})
                stars = by_star.setdefault(category, {})
                stars[str(confidence)] = stars.get(str(confidence), 0) + 1

        # --- Detail lists (bounded, highest priority kept) ---
        genomic_start = variant.get("genomic_start")
        detail = {
            "position": position,
            "protein_change": protein_change,
            "cdna_change": variant.get("cdna_change", ""),
            "accession": variant.get("accession", ""),
            "classification": variant.get("classification", ""),
            "category": category,
            "effect_category": effect_category,
            "review_status": variant.get("review_status", ""),
            "confidence": confidence,
            "molecular_consequences": mol_consequences,
            "variant_type": variant.get("variant_type", ""),
            "title": variant.get("title", ""),
            "chromosome": variant.get("chromosome"),
            "genomic_start": genomic_start,
            "genomic_end": variant.get("genomic_end"),
        }
        if position:
            self.protein_variants_total += 1
            self._keep(self.protein_variants, detail, position)
        if genomic_start is not None:
            self.genomic_variants_total += 1
            self._keep(self.genomic_variants, detail, position or genomic_start)

        # --- Other classification counts ---
        if not is_pathogenic and "benign" in classification:
            if "likely" in classification:
                self.likely_benign_count += 1
            elif "/" not in classification:
                self.benign_count += 1
        elif "uncertain" in classification or "vus" in classification:
            self.vus_count += 1
        elif "conflicting" in classification:
            self.conflicting_count += 1
        elif "not provided" in classification:
            self.not_provided_count += 1

        # --- High-confidence counting ---
        confidence2 = self._confidence_levels.get(variant["review_status"], 0)
        if confidence2 >= 3:
            self.high_confidence_count += 1

        # --- Variant type ---
        vtype = variant.get("variant_type", "")
        self.variant_type_counts[vtype] = self.variant_type_counts.get(vtype, 0) + 1

        # --- Traits ---
        for trait in variant.get("traits", []):
            name = trait.get("name")
            if name:
                self.traits_summary[name] = self.traits_summary.get(name, 0) + 1

        # --- Molecular consequence counts + consequence categories ---
        for consequence in mol_consequences:
            self.molecular_consequences[consequence] = (
                self.molecular_consequences.get(consequence, 0) + 1
            )
            consequence_lower = consequence.lower()
            if consequence_lower in self._TRUNCATING:
                self.consequence_categories["truncating"] += 1
            elif consequence_lower in self._SPLICE or "splice" in consequence_lower:
                self.consequence_categories["splice_region"] += 1
            elif "missense" in consequence_lower:
                self.consequence_categories["missense"] += 1
            elif "synonymous" in consequence_lower:
                self.consequence_categories["synonymous"] += 1
            elif "inframe" in consequence_lower:
                self.consequence_categories["inframe"] += 1
            elif "UTR" in consequence:
                self.consequence_categories["regulatory"] += 1
            elif "intron" in consequence_lower:
                self.consequence_categories["intronic"] += 1
            else:
                self.consequence_categories["other"] += 1

    # ------------------------------------------------------------------ #

    def _select(self, buckets: dict[str, list[Any]]) -> list[dict[str, Any]]:
        """Fill max_detail slots by interleaving categories, then sort by position."""
        order = [c for c in _CATEGORY_ORDER if c in buckets]
        order += sorted(c for c in buckets if c not in _CATEGORY_ORDER)
        picked: list[Any] = []
        for rank in range(self._max_detail):
            row = [buckets[c][rank] for c in order if rank < len(buckets[c])]
            if not row:
                break
            picked.extend(row[: self._max_detail - len(picked)])
            if len(picked) >= self._max_detail:
                break
        picked.sort(key=lambda e: e[1])
        return [e[2] for e in picked]

    def finalize(self) -> dict[str, Any]:
        """Return the same stats dict that ``_aggregate_variants()`` produces."""
        total = self.total_count

        top_consequences = sorted(
            self.molecular_consequences.items(), key=lambda x: x[1], reverse=True
        )[:10]
        top_molecular_consequences = [
            {"consequence": c[0], "count": c[1]} for c in top_consequences
        ]

        percentages: dict[str, float] = {}
        if total > 0:
            for cat_name in self.consequence_categories:
                percentages[f"{cat_name}_percentage"] = round(
                    (self.consequence_categories[cat_name] / total) * 100, 1
                )

        top_traits_sorted = sorted(self.traits_summary.items(), key=lambda x: x[1], reverse=True)[
            :5
        ]
        top_traits = [{"trait": t[0], "count": t[1]} for t in top_traits_sorted]

        high_confidence_percentage = 0.0
        pathogenic_percentage = 0.0
        if total > 0:
            high_confidence_percentage = round((self.high_confidence_count / total) * 100, 1)
            pathogenic_percentage = round(
                ((self.pathogenic_count + self.likely_pathogenic_count) / total) * 100,
                1,
            )

        has_pathogenic = self.pathogenic_count > 0 or self.likely_pathogenic_count > 0

        stats: dict[str, Any] = {
            "total_count": total,
            "pathogenic_count": self.pathogenic_count,
            "likely_pathogenic_count": self.likely_pathogenic_count,
            "vus_count": self.vus_count,
            "benign_count": self.benign_count,
            "likely_benign_count": self.likely_benign_count,
            "conflicting_count": self.conflicting_count,
            "not_provided_count": self.not_provided_count,
            "high_confidence_count": self.high_confidence_count,
            "variant_type_counts": self.variant_type_counts,
            "molecular_consequences": self.molecular_consequences,
            "protein_variants": self._select(self.protein_variants),
            "genomic_variants": self._select(self.genomic_variants),
            "protein_variants_total": self.protein_variants_total,
            "genomic_variants_total": self.genomic_variants_total,
            "missense_residues": [
                {
                    "residue": residue,
                    "ref": ref,
                    "counts": {cat: dict(sorted(stars.items())) for cat, stars in counts.items()},
                    **({"tx": tx} if tx else {}),
                }
                for (tx, residue, ref), counts in sorted(self.missense_residues.items())
            ],
            "consequence_categories": self.consequence_categories,
            "top_molecular_consequences": top_molecular_consequences,
            "top_traits": top_traits,
            "high_confidence_percentage": high_confidence_percentage,
            "pathogenic_percentage": pathogenic_percentage,
            "has_pathogenic": has_pathogenic,
        }
        stats.update(percentages)
        return stats


def parse_variant_row(row: dict[str, str], confidence_levels: dict[str, int]) -> dict[str, Any]:
    """Parse one TSV row from variant_summary.txt into a normalized variant dict.

    The output schema matches the structure expected by _aggregate_variants():
    variant_id, accession, title, variant_type, classification, review_status,
    traits, molecular_consequences, chromosome, genomic_start, genomic_end,
    protein_change, cdna_change.

    Args:
        row: Dict with TSV column names as keys.
        confidence_levels: ReviewStatus → star mapping.

    Returns:
        Normalized variant dictionary.
    """
    name = row.get("Name", "")
    clinical_sig = row.get("ClinicalSignificance", "")
    review_status = row.get("ReviewStatus", "")
    variation_id = row.get("VariationID", "")

    protein_change = parse_protein_change(name)
    effect_category = infer_effect_category(name)
    mol_consequences = infer_molecular_consequences(name, effect_category)

    # Parse traits from PhenotypeList (pipe-separated)
    phenotype_list = row.get("PhenotypeList", "")
    traits: list[dict[str, Any]] = []
    if phenotype_list and phenotype_list not in ("-", "not provided", "not specified"):
        for pheno in phenotype_list.split("|"):
            pheno = pheno.strip()
            if pheno and pheno not in ("not provided", "not specified"):
                traits.append({"name": pheno, "omim_id": None, "medgen_id": None})

    # Parse genomic coordinates
    genomic_start = _parse_coordinate(row.get("Start", ""))
    genomic_end = _parse_coordinate(row.get("Stop", ""))

    return {
        "variant_id": variation_id,
        "accession": format_accession(variation_id),
        "title": name,
        "variant_type": row.get("Type", ""),
        "classification": clinical_sig if clinical_sig else "Not classified",
        "review_status": review_status if review_status else "No data",
        "traits": traits,
        "molecular_consequences": mol_consequences,
        "chromosome": row.get("Chromosome", ""),
        "genomic_start": genomic_start,
        "genomic_end": genomic_end,
        "protein_change": protein_change,
        "cdna_change": name,
    }
