"""Several Ensembl loci can share a gene name; a record must describe exactly one of them."""

import uuid

import pytest

from app.models.gene import Gene
from app.models.gene_annotation import GeneAnnotation
from app.pipeline.sources.annotations.ensembl import EnsemblAnnotationSource


def _locus(gene_id, name, biotype, start, tag, exons=1):
    """GTF lines of one gene with one transcript."""
    tx = gene_id.replace("ENSG", "ENST")
    base = f'gene_id "{gene_id}"; gene_name "{name}"; gene_biotype "{biotype}";'
    tx_attrs = f'{base} transcript_id "{tx}"; transcript_biotype "{biotype}"; tag "{tag}";'

    def line(feature, begin, end, attrs):
        return f"16\thavana\t{feature}\t{begin}\t{end}\t.\t+\t.\t{attrs}\n"

    return (
        line("gene", start, start + 999, base)
        + line("transcript", start, start + 999, tx_attrs)
        + "".join(
            line(
                "exon",
                start + 10 * n,
                start + 10 * n + 5,
                f'{tx_attrs} exon_id "E{n}"; exon_number "{n + 1}";',
            )
            for n in range(exons)
        )
    )


@pytest.fixture
def make(db_session, tmp_path):
    async def build(*loci):
        gtf = tmp_path / "loci.gtf"
        gtf.write_text("".join(loci))
        source = EnsemblAnnotationSource(db_session)
        source._bulk_data = source.parse_bulk_file(gtf)
        source._mane_data = {}
        return source

    return build


@pytest.fixture
def gene(db_session):
    tag = uuid.uuid4().hex[:6].upper()
    gene = Gene(approved_symbol=f"DUP{tag}", hgnc_id=f"HGNC:DUP{tag}")
    db_session.add(gene)
    db_session.flush()
    return gene


def _describes_one_locus(record, gene_id, start, exons):
    transcript = record["canonical_transcript"]
    assert (record["gene_id"], record["start"]) == (gene_id, start)
    assert transcript["transcript_id"] == gene_id.replace("ENSG", "ENST")
    assert (transcript["start"], record["transcript_count"]) == (start, 1)
    assert record["exon_count"] == exons


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_protein_coding_locus_wins_in_any_file_order(make, gene, reverse):
    loci = [
        _locus("ENSG01", gene.approved_symbol, "lncRNA", 1000, "Ensembl_canonical"),
        _locus("ENSG02", gene.approved_symbol, "protein_coding", 5000, "MANE_Select", exons=3),
        _locus("ENSG03", gene.approved_symbol, "protein_coding", 9000, "Ensembl_canonical"),
    ]
    source = await make(*(reversed(loci) if reverse else loci))

    _describes_one_locus(await source.fetch_annotation(gene), "ENSG02", 5000, 3)


def _add_hgnc_record(db_session, gene, symbol, hgnc_id):
    record = {"symbol": symbol, "hgnc_id": hgnc_id, "ensembl_gene_id": "ENSG01"}
    db_session.add(GeneAnnotation(gene_id=gene.id, source="hgnc", annotations=record))
    db_session.flush()


@pytest.mark.asyncio
async def test_hgnc_ensembl_id_decides_where_known(make, db_session, gene):
    _add_hgnc_record(db_session, gene, gene.approved_symbol, gene.hgnc_id)
    source = await make(
        # Ensembl may still use an older name for the locus HGNC points to
        _locus("ENSG01", "OLDNAME", "protein_coding", 1000, "Ensembl_canonical", exons=2),
        _locus("ENSG02", gene.approved_symbol, "protein_coding", 5000, "MANE_Select"),
    )

    _describes_one_locus((await source.fetch_batch([gene]))[gene.id], "ENSG01", 1000, 2)


@pytest.mark.asyncio
async def test_record_of_another_gene_does_not_decide(make, db_session, gene):
    """A wrong stored HGNC ID fetches another gene's HGNC record (DLX4 had PHIP's)."""
    _add_hgnc_record(db_session, gene, "PHIP", gene.hgnc_id)
    source = await make(
        _locus("ENSG01", "PHIP", "protein_coding", 1000, "MANE_Select"),
        _locus("ENSG02", gene.approved_symbol, "protein_coding", 5000, "MANE_Select"),
    )

    _describes_one_locus(await source.fetch_annotation(gene), "ENSG02", 5000, 1)
