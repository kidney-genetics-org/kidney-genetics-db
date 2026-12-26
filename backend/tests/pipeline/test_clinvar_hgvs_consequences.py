"""Consequence of ClinVar names (real HGVS forms), coordinates and gene join."""

import csv
import gzip

import pytest

from app.models.gene import Gene
from app.models.gene_annotation import GeneAnnotation
from app.pipeline.sources.annotations.clinvar import ClinVarAnnotationSource
from app.pipeline.sources.annotations.clinvar_utils import (
    GeneAccumulator,
    infer_effect_category,
    infer_molecular_consequences,
    parse_variant_row,
)

PKD1 = "NM_001009944.3(PKD1):"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "category", "consequence"),
    [
        # Stop codon: retained, lost, gained
        ("c.12912A>G (p.Ter4304=)", "synonymous", "synonymous variant"),
        ("c.12910T>C (p.Ter4304Gln)", "other", "stop lost"),
        ("c.12910T>C (p.Ter4304GlnextTer31)", "other", "stop lost"),
        ("c.12910T>C (p.Ter4304Glnext*31)", "other", "stop lost"),
        ("c.7288C>T (p.Arg2430Ter)", "truncating", "nonsense"),
        ("c.7288C>T (p.Arg2430*)", "truncating", "nonsense"),
        ("c.7288_7290delinsTAA (p.Arg2430_Gly2431delinsTer)", "truncating", "nonsense"),
        ("c.5014_5015del (p.Arg1672fs)", "truncating", "frameshift variant"),
        ("c.5014_5015del (p.Arg1672GlyfsTer98)", "truncating", "frameshift variant"),
        ("c.12901_12912del (p.Leu4301_Ter4304del)", "other", "stop lost"),
        # The stop itself stays when residues are inserted in front of it
        ("c.12909_12910insAAA (p.Val4303_Ter4304insLys)", "inframe", "inframe_indel"),
        # Start codon
        ("c.1A>G (p.Met1?)", "truncating", "start lost"),
        ("c.1A>G (p.Met1Val)", "truncating", "start lost"),
        ("c.1_9del (p.Met1_Ala3del)", "truncating", "start lost"),
        ("c.-5_10del", "truncating", "start lost"),
        ("c.36A>G (p.Met12Val)", "missense", "missense variant"),
        # UTR
        ("c.*123del", "other", "3 prime UTR variant"),
        ("c.*12A>G", "other", "3 prime UTR variant"),
        ("c.-45_-43del", "other", "5 prime UTR variant"),
        ("c.-45G>A", "other", "5 prime UTR variant"),
        # Introns: canonical sites, also as part of a range or in a UTR intron
        ("c.215+1del", "splice_region", "splice donor variant"),
        ("c.216-2del", "splice_region", "splice acceptor variant"),
        ("c.215_215+4del", "splice_region", "splice donor variant"),
        ("c.216-5_220del", "splice_region", "splice acceptor variant"),
        ("c.-15+1G>A", "splice_region", "splice donor variant"),
        ("c.216-10_216-5del", "intronic", "intron variant"),
        ("c.215+3_215+6del", "intronic", "intron variant"),
        ("c.215+100_216-100del", "intronic", "intron variant"),
        # Removes whole exons between UTR and coding sequence
        ("c.50+5_*10-5del", "splice_region", "splice acceptor variant"),
        ("c.-50+5_-10-5del", "splice_region", "splice acceptor variant"),
        ("c.-1+5_1-5del", "intronic", "intron variant"),
        # Repeats
        ("c.1210-34TG[11]T[5]", "intronic", "intron variant"),
        ("c.215-18TC[4]", "intronic", "intron variant"),
        ("c.123+9GT[8]", "intronic", "intron variant"),
        ("c.123+2T[3]", "splice_region", "splice donor variant"),
        ("c.52CAG[23]", "other", "other"),
        # Whole exons and genomic events: the name does not state the effect
        ("c.(215+1_216-1)_(287+1_288-1)del", "other", "other"),
        ("c.216-?_287+?del", "other", "other"),
        # Coding indels
        ("c.7288_7290del (p.Arg2430del)", "inframe", "inframe_indel"),
        ("c.7288_7290del", "inframe", "inframe_indel"),
        ("c.7288_7291del", "truncating", "frameshift variant"),
        ("c.7288_7289insAC", "truncating", "frameshift variant"),
        ("c.7288_7289insACG", "inframe", "inframe_indel"),
        ("c.7288_7289insA[3]", "inframe", "inframe_indel"),
        ("c.7288_7289insAluY", "other", "other"),
        ("c.7288_7289insCTNNNN", "other", "other"),
        ("c.7288_7289insG[NC_000001.11:g.1_200]", "other", "other"),
        ("c.7288_7289insAAAAA(20)", "other", "other"),
        ("c.7288_7290delinsAluY", "other", "other"),
        ("c.7288_7290delAAGinsTT", "truncating", "frameshift variant"),
    ],
)
def test_consequence_of_transcript_names(name, category, consequence):
    name = PKD1 + name
    assert infer_effect_category(name) == category
    assert infer_molecular_consequences(name, category) == [consequence]


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "NC_000016.9:g.(?_2138711)_(2185690_?)del",
        "NC_000016.10:g.2100000_2100300del",
        "GRCh37/hg19 16p13.3(chr16:2138711-2185690)x1",
        "NR_024040.1(PKD1-AS1):n.44+1del",
        "Single allele",
    ],
)
def test_genomic_and_noncoding_names_are_not_called_inframe(name):
    assert infer_effect_category(name) == "other"


@pytest.mark.unit
def test_consequence_buckets_of_the_gene_summary():
    names = ["c.1A>G (p.Met1?)", "c.*123del", "c.215+1del"]
    accumulator = GeneAccumulator({}, 10)
    for i, name in enumerate(names):
        accumulator.add_variant(parse_variant_row({"Name": PKD1 + name, "VariationID": str(i)}, {}))
    categories = accumulator.finalize()["consequence_categories"]
    assert (categories["truncating"], categories["regulatory"]) == (1, 1)
    assert categories["inframe"] == 0


@pytest.mark.unit
@pytest.mark.parametrize("missing", ["-1", "0", "-", "na", ""])
def test_missing_coordinates_become_none(missing):
    variant = parse_variant_row({"Name": "x", "Start": missing, "Stop": missing}, {})
    assert (variant["genomic_start"], variant["genomic_end"]) == (None, None)


COLUMNS = ["GeneSymbol", "HGNC_ID", "Name", "VariationID", "Assembly", "ClinicalSignificance"]


def _parse(tmp_path, rows):
    path = tmp_path / "variant_summary.txt.gz"
    with gzip.open(path, "wt") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(COLUMNS)
        writer.writerows([*row, "Pathogenic"] for row in rows)
    source = ClinVarAnnotationSource.__new__(ClinVarAnnotationSource)
    source._review_confidence_levels = {}
    source._target_hgnc_ids = {"HGNC:9008": "PKD1", "HGNC:24650": "CPLANE1"}
    data = source._parse_variant_summary(path, {"PKD1", "CPLANE1", "NOID"})
    return {gene: summary["total_variants"] for gene, summary in data.items()}


@pytest.mark.unit
def test_rows_join_by_hgnc_id_before_symbol(tmp_path):
    rows = [
        ("C5orf42", "HGNC:24650", "old symbol of our gene", "1", "GRCh38"),
        ("PKD1", "HGNC:9008", "plain match", "2", "GRCh38"),
        ("PKD1", "HGNC:9407", "another gene once called PKD1", "3", "GRCh38"),
        ("PKD1;TSC2", "-", "several genes: no ID", "4", "GRCh38"),
        ("NOID", "HGNC:1", "our gene has no known ID", "5", "GRCh38"),
    ]
    assert _parse(tmp_path, rows) == {"CPLANE1": 1, "PKD1": 2, "NOID": 1}


@pytest.mark.unit
def test_rows_of_other_genes_do_not_scan_all_target_genes():
    """Most of the millions of rows name no gene of ours: a scan for each took about an hour."""

    class Ids(dict):
        def values(self):
            raise AssertionError("scanned all target genes")

    source = ClinVarAnnotationSource.__new__(ClinVarAnnotationSource)
    source._target_hgnc_ids = Ids({"HGNC:9008": "PKD1"})
    assert source._row_genes({"GeneSymbol": "BRCA2", "HGNC_ID": "HGNC:1101"}, {"PKD1"}) == []


def _target_ids(db_session, stored_id, record):
    """Which HGNC IDs ClinVar joins on for a DLX4 stored with ``stored_id``."""
    db_session.query(Gene).filter(Gene.hgnc_id == stored_id).delete()
    gene = Gene(approved_symbol="DLX4", hgnc_id=stored_id)
    db_session.add(gene)
    db_session.flush()
    if record:
        db_session.add(GeneAnnotation(gene_id=gene.id, source="hgnc", annotations=record))
        db_session.flush()
    source = ClinVarAnnotationSource.__new__(ClinVarAnnotationSource)
    source.session = db_session
    assert "DLX4" in source._load_target_genes()
    return {i for i, symbol in source._target_hgnc_ids.items() if symbol == "DLX4"}, source


@pytest.mark.parametrize(
    ("stored_id", "record", "joined"),
    [
        ("HGNC:2917", {"hgnc_id": "HGNC:2917", "symbol": "DLX4"}, {"HGNC:2917"}),
        (
            "HGNC:2917",
            {"hgnc_id": "HGNC:2917", "symbol": "N", "prev_symbol": ["DLX4"]},
            {"HGNC:2917"},
        ),
        # PHIP's ID stored on DLX4 (migration 0016), with each record that can come with it
        ("HGNC:15673", {"hgnc_id": "HGNC:2917", "symbol": "DLX4"}, set()),
        ("HGNC:15673", {"hgnc_id": "HGNC:15673", "symbol": "PHIP"}, set()),
        ("HGNC:15673", None, set()),
    ],
)
def test_only_a_corroborated_hgnc_id_joins(db_session, tmp_path, stored_id, record, joined):
    ids, source = _target_ids(db_session, stored_id, record)
    assert ids == joined

    path = tmp_path / "variant_summary.txt"
    phip = "PHIP\tHGNC:15673\tNM_017934.7(PHIP):c.100C>T (p.Arg34Ter)\t1\tGRCh38\tPathogenic\n"
    dlx4 = "DLX4\tHGNC:2917\tNM_138281.3(DLX4):c.5G>A (p.Arg2Gln)\t2\tGRCh38\tPathogenic\n"
    path.write_text("\t".join(COLUMNS) + "\n" + phip + dlx4)
    source._review_confidence_levels = {}
    summary = source._parse_variant_summary(path, {"DLX4"})["DLX4"]
    assert summary["total_variants"] == 1
    assert summary["consequence_categories"]["truncating"] == 0  # PHIP's nonsense variant
