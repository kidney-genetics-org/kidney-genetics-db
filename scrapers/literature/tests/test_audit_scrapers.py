"""Regression tests for literature scraper processors, base dir setup, and diagnostics hygiene."""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from base_literature_scraper import BaseLiteratureScraper  # noqa: E402
from processors.pmid_33664247 import PMID33664247Processor  # noqa: E402
from processors.remaining_processors import (  # noqa: E402
    PMID29801666Processor,
    PMID31027891Processor,
)


def test_base_literature_scraper_creates_output_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(
        BaseLiteratureScraper,
        "_setup_logging",
        lambda self: logging.getLogger("test_base_literature_scraper"),
    )
    output_dir = tmp_path / "nested" / "output"
    assert not output_dir.exists()
    scraper = BaseLiteratureScraper(
        config={
            "data_dir": str(tmp_path / "data"),
            "output_dir": str(output_dir),
            "logging": {"level": "WARNING"},
        }
    )
    assert scraper.output_dir == output_dir
    assert output_dir.is_dir()


def test_pmid_29801666_filters_to_column_zero(monkeypatch):
    proc = PMID29801666Processor()
    fake_tables = [
        {
            "table_index": 0,
            "cells": [
                {"cell_id": 1, "row": 0, "col": 0, "text": "Gene"},
                {"cell_id": 2, "row": 0, "col": 1, "text": "OMIM"},
                {"cell_id": 3, "row": 1, "col": 0, "text": "PKD1"},
                {"cell_id": 4, "row": 1, "col": 1, "text": "ADPKD"},
                {"cell_id": 5, "row": 2, "col": 0, "text": "COL4A5"},
                {"cell_id": 6, "row": 2, "col": 1, "text": "OTHERGENE"},
            ],
        }
    ]
    monkeypatch.setattr(proc.extractor, "extract_tables_with_metadata", lambda _p: fake_tables)
    assert proc.process(Path("dummy.docx")) == ["COL4A5", "PKD1"]


def test_pmid_31027891_filters_to_column_seven(monkeypatch):
    proc = PMID31027891Processor()
    fake_tables = [
        {
            "table_index": 0,
            "cells": [
                {"cell_id": 1, "row": 0, "col": 0, "text": "NOISE1"},
                {"cell_id": 8, "row": 0, "col": 7, "text": "GENE SYMBOL"},
                {"cell_id": 9, "row": 1, "col": 0, "text": "NOISE2"},
                {"cell_id": 16, "row": 1, "col": 7, "text": "PKD1, NPHS2"},
            ],
        }
    ]
    monkeypatch.setattr(proc.extractor, "extract_tables_with_metadata", lambda _p: fake_tables)
    assert proc.process(Path("dummy.docx")) == ["NPHS2", "PKD1"]


def test_pmid_33664247_keeps_orf_genes_and_rejects_prose(monkeypatch):
    proc = PMID33664247Processor()
    fake_lines = [
        "Alport syndrome Panel: PKD1, C5orf42, C21orf2 or COL4A5",
        "Nephrotic syndrome testing deletions or insertions VOUS",
    ]
    monkeypatch.setattr(
        proc.extractor,
        "extract_lines",
        lambda _p, skip_lines=0: fake_lines,
    )
    genes = proc.process(Path("dummy.pdf"))
    assert genes == ["C21orf2", "C5orf42", "COL4A5", "PKD1"]
    assert proc._is_valid_gene_symbol("C5orf42") is True
    assert proc._is_valid_gene_symbol("C21orf2") is True
    assert proc._is_valid_gene_symbol("Alport") is False


def test_mayo_clinic_scraper_has_no_disable_web_security():
    mayo = Path(__file__).resolve().parents[2] / "diagnostics" / "providers" / "mayo_clinic.py"
    assert "--disable-web-security" not in mayo.read_text(encoding="utf-8")
