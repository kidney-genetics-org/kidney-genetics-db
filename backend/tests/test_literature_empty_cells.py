"""Empty and numeric cells of an uploaded literature table (pandas reads empty ones as NaN)."""

import pytest

from app.models.gene import Gene, GeneEvidence
from app.pipeline.sources.unified.literature import LiteratureSource

CSV = b"""symbol,hgnc_id,publication_id,title,journal,pmid
PKD1,HGNC:9008,12345678,Cystic kidneys,Kidney Int,12345678
PKD1,,12345679,,,12345679
PKD2,,12345678,,,
"""


async def _process(source: LiteratureSource) -> dict:
    return await source.process_data(source._parse_csv(CSV, "csv"))


@pytest.mark.asyncio
async def test_empty_cells_are_not_stored_as_nan_and_ids_stay_integers():
    genes = await _process(LiteratureSource())

    assert "nan" not in str(genes)
    assert genes["PKD1"]["hgnc_ids"] == ["HGNC:9008"]
    assert genes["PKD1"]["publications"] == ["12345678", "12345679"]
    assert genes["PKD1"]["publication_details"] == {
        "12345678": {"pmid": "12345678", "title": "Cystic kidneys", "journal": "Kidney Int"},
        "12345679": {"pmid": "12345679"},
    }
    assert genes["PKD2"]["hgnc_ids"] == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_next_upload_removes_a_stored_nan_hgnc_id(db_session):
    gene = Gene(approved_symbol="KGTLITNAN", hgnc_id="HGNC:9936810")
    db_session.add(gene)
    db_session.flush()
    db_session.add(
        GeneEvidence(
            gene_id=gene.id,
            source_name="Literature",
            evidence_data={"publications": ["1"], "publication_count": 1, "hgnc_ids": ["nan"]},
        )
    )
    db_session.flush()
    data = {"KGTLITNAN": {"publications": ["2"], "hgnc_ids": [], "publication_details": {}}}

    await LiteratureSource(db_session=db_session).store_evidence(db_session, data)
    db_session.flush()

    row = db_session.query(GeneEvidence).filter_by(gene_id=gene.id).one()
    assert row.evidence_data["hgnc_ids"] == []
    assert row.evidence_data["publications"] == ["1", "2"]
