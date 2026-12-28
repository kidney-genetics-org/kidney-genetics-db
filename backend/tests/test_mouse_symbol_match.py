"""MouseMine answers a LOOKUP with synonyms too; only the gene's own rows may be stored."""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.gene import Gene
from app.models.gene_annotation import GeneAnnotation
from app.pipeline.sources.annotations.mpo_mgi import MPOMGIAnnotationSource

KIDNEY = "MP:0000519"


def _row(human_id, human, mouse):
    return [human_id, human, "H. sapiens", "MGI:1", mouse, "M. musculus", KIDNEY, "hydroureter"]


@pytest.fixture
def make(db_session):
    """Build a source whose MouseMine returns ``rows`` (LOOKUP) and ``zygosity`` rows."""

    def build(rows, zygosity=()):
        source = MPOMGIAnnotationSource(db_session)
        source._mpo_terms_cache = {KIDNEY}
        source.apply_rate_limit = AsyncMock()

        def reply(data):
            response = MagicMock(status_code=200)
            response.json.return_value = {"results": [list(r) for r in data]}
            return response

        async def post(url, **kwargs):
            return reply(zygosity if "query/results" in url else rows)

        client = MagicMock(
            get=AsyncMock(return_value=reply(rows)), post=AsyncMock(side_effect=post)
        )
        source.get_http_client = AsyncMock(return_value=client)
        source.client = client
        return source

    return build


@pytest.fixture
def gene(db_session):
    """MM1NEW, which MouseMine may still call MM1OLD."""
    tag = uuid.uuid4().hex[:5].upper()
    gene = Gene(approved_symbol=f"MM{tag}NEW", hgnc_id=f"HGNC:{int(tag, 16)}")
    db_session.add(gene)
    db_session.flush()
    db_session.add(
        GeneAnnotation(
            gene_id=gene.id,
            source="hgnc",
            annotations={
                "hgnc_id": gene.hgnc_id,
                "symbol": gene.approved_symbol,
                "ncbi_gene_id": "987654",
                "prev_symbol": [f"MM{tag}OLD"],
            },
        )
    )
    db_session.flush()
    gene.old_symbol = f"MM{tag}OLD"
    return gene


@pytest.mark.asyncio
async def test_single_gene_asks_for_the_exact_mouse_symbol(make, gene):
    source = make(
        [_row(gene.hgnc_id, gene.approved_symbol, "Pkd1")], [["Pkd1", "hm", KIDNEY, "hydroureter"]]
    )

    result = await source.fetch_annotation(gene)

    assert result["zygosity_analysis"]["summary"] == "hm (true); ht (false)"
    # No CONTAINS query: "Pkd1" would also match Pkd1l1, Pkd1l2, ...
    assert source.client.get.await_count == 1
    sent = json.dumps([str(c) for c in source.client.post.await_args_list])
    assert "CONTAINS" not in sent and "Pkd1" in sent


@pytest.mark.asyncio
async def test_single_gene_ignores_rows_of_a_synonym(make, gene):
    """ "PKD1" is a synonym of PRKD1; MouseMine returns both."""
    source = make(
        [_row(gene.hgnc_id, gene.approved_symbol, "Pkd1"), _row("HGNC:9407", "PRKD1", "Prkd1")]
    )
    assert (await source.query_mousemine_phenotypes(gene.approved_symbol, {KIDNEY}))[
        "mouse_orthologs"
    ] == ["Pkd1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("row_id", ["own hgnc", "987654", "", None])
async def test_renamed_gene_is_found_under_its_old_symbol(make, gene, row_id):
    row_id = gene.hgnc_id if row_id == "own hgnc" else row_id
    source = make([_row(row_id, gene.old_symbol, "Mm1")])

    single = await source.query_mousemine_phenotypes(gene.approved_symbol, {KIDNEY})
    bulk = await source._bulk_query_phenotypes([gene.approved_symbol], {KIDNEY})

    assert single["mouse_orthologs"] == bulk[gene.approved_symbol]["mouse_orthologs"] == ["Mm1"]


@pytest.mark.asyncio
async def test_unclear_match_is_not_stored_as_no_phenotype(make, gene):
    source = make([_row("", "SOMEALIAS", "Mm9")])

    bulk = await source._bulk_query_phenotypes([gene.approved_symbol], {KIDNEY})
    assert gene.approved_symbol not in bulk  # left to the per-gene fallback

    assert await source.fetch_annotation(gene) is None
    assert gene.id in source.failed_gene_ids


@pytest.mark.asyncio
async def test_rows_of_another_known_gene_mean_no_phenotype(make, gene):
    source = make([_row("HGNC:1", "OTHERGENE", "Oth1")])

    bulk = await source._bulk_query_phenotypes([gene.approved_symbol], {KIDNEY})

    assert bulk[gene.approved_symbol]["has_kidney_phenotype"] is False
    assert bulk[gene.approved_symbol]["mouse_orthologs"] == []


@pytest.mark.asyncio
async def test_wrong_stored_hgnc_id_brings_no_foreign_rows(make, db_session, gene):
    """DLX4 was once stored with PHIP's HGNC ID (migration 0016)."""
    right_id, gene.hgnc_id = gene.hgnc_id, "HGNC:15673"
    db_session.flush()
    source = make([_row("HGNC:15673", "PHIP", "Phip")])

    bulk = await source._bulk_query_phenotypes([gene.approved_symbol], {KIDNEY})
    assert gene.approved_symbol not in bulk
    assert await source.query_mousemine_phenotypes(gene.approved_symbol, {KIDNEY}) is None

    gene.hgnc_id = right_id  # repaired: the row is now known to be another gene's
    db_session.flush()
    bulk = await source._bulk_query_phenotypes([gene.approved_symbol], {KIDNEY})
    assert bulk[gene.approved_symbol]["mouse_orthologs"] == []
