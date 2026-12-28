"""Creating a gene that cannot be stored answers 422, never a "database unavailable" 503 or 500."""

from unittest.mock import patch

import pytest

from app.core.dependencies import require_curator
from app.main import app

GENE = {"approved_symbol": "ZZCONFLICT", "hgnc_id": "HGNC:99000901"}


@pytest.fixture
def client(async_client):
    app.dependency_overrides[require_curator] = lambda: None  # async_client clears the overrides
    return async_client


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "field"),
    [
        (GENE, "approved_symbol"),
        ({**GENE, "approved_symbol": "ZZOTHER"}, "hgnc_id"),
    ],
)
async def test_duplicate_gene(client, body, field):
    assert (await client.post("/api/genes/", json=GENE)).status_code == 200
    response = await client.post("/api/genes/", json=body)
    assert response.status_code == 422
    assert field in response.text and "already exists" in response.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_duplicate_that_a_concurrent_request_creates(client):
    assert (await client.post("/api/genes/", json=GENE)).status_code == 200
    # The other request commits between this one's checks and its insert
    with patch("app.crud.gene.gene_crud.get_by_hgnc_id", return_value=None):
        response = await client.post("/api/genes/", json={**GENE, "approved_symbol": "ZZOTHER"})
    assert response.status_code == 422
    assert "hgnc_id" in response.text and "already exists" in response.text


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [("approved_symbol", "ZZ\x00"), ("hgnc_id", "HGNC:\x00"), ("aliases", ["ok", "a\x00"])],
)
async def test_nul_in_the_body(client, field, value):
    response = await client.post("/api/genes/", json={**GENE, field: value})
    assert response.status_code == 422
    assert field in response.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_genes_without_an_hgnc_id_do_not_conflict(client):
    for symbol in ("ZZNOID1", "ZZNOID2"):
        response = await client.post("/api/genes/", json={"approved_symbol": symbol})
        assert response.status_code == 200
