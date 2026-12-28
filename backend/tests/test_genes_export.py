"""#559: /api/genes/export returns all matching filtered genes as CSV or JSON."""

import csv
import io

import pytest
from sqlalchemy import text

from app.api.endpoints.genes import _csv_safe_cell
from app.models.gene import Gene


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PKD1", "PKD1"),
        ("=CMD()", "'=CMD()"),
        ("+1+2", "'+1+2"),
        ("-risk", "'-risk"),
        ("@SUM", "'@SUM"),
        ("\tcell", "'\tcell"),
        ("\rcell", "'\rcell"),
        (42.5, 42.5),
        (-0.5, -0.5),
        (None, ""),
    ],
)
def test_csv_safe_cell_guards_formulas_without_touching_numbers(raw, expected):
    assert _csv_safe_cell(raw) == expected


@pytest.mark.asyncio
async def test_export_genes_csv_and_json_honour_filters(async_client, db_session):
    g1 = Gene(approved_symbol="EXPONE", hgnc_id="HGNC:999801", aliases=["=BADALIAS"])
    g2 = Gene(approved_symbol="EXPTWO", hgnc_id="HGNC:999802", aliases=["SAFE"])
    db_session.add_all([g1, g2])
    db_session.flush()
    db_session.execute(
        text(
            "INSERT INTO gene_evidence (gene_id, source_name, evidence_data) "
            "VALUES (:id1, 'ClinGen', '{}'::jsonb), (:id2, 'HPO', '{}'::jsonb)"
        ),
        {"id1": g1.id, "id2": g2.id},
    )
    db_session.commit()

    csv_resp = await async_client.get(
        "/api/genes/export",
        params={"format": "csv", "filter[search]": "EXP", "filter[hide_zero_scores]": "false"},
    )
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    by_symbol = {r["approved_symbol"]: r for r in rows}
    assert set(by_symbol) >= {"EXPONE", "EXPTWO"}
    assert by_symbol["EXPONE"]["aliases"] == "'=BADALIAS"
    assert by_symbol["EXPONE"]["sources"] == "ClinGen"

    json_resp = await async_client.get(
        "/api/genes/export",
        params={
            "format": "json",
            "filter[search]": "EXP",
            "filter[source]": "ClinGen",
            "filter[hide_zero_scores]": "false",
        },
    )
    assert json_resp.status_code == 200
    payload = json_resp.json()
    assert [r["approved_symbol"] for r in payload] == ["EXPONE"]

    bad = await async_client.get("/api/genes/export", params={"format": "xml"})
    assert bad.status_code == 400
