"""Hyphenated and orf symbols survive, and no symbol is shortened to another gene."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import filter_config  # noqa: E402
from providers.blueprint_genetics import BlueprintGeneticsScraper  # noqa: E402
from providers.centogene import CentogeneScraper  # noqa: E402
from providers.invitae import InvitaeScraper  # noqa: E402
from providers.mayo_clinic import MayoClinicScraper  # noqa: E402
from providers.mvz_medicover import MVZMedicoverScraper  # noqa: E402
from providers.natera import NateraScraper  # noqa: E402
from utils import clean_gene_symbol, find_gene_symbols  # noqa: E402

SPECIAL = ["C8orf37", "CXorf56", "GNAS-AS1", "MT-TL1", "NKX2-5"]


@pytest.fixture
def make(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # data/ and output/ are relative

    def build(cls, provider_id):
        cfg = {"url": "https://provider.test"}
        return cls({"rate_limit": 0, "scrapers": {provider_id: cfg}})

    return build


@pytest.mark.parametrize("symbol", ["PKD1", "C3", "H1-0", "HLA-DQA1", *SPECIAL])
def test_clean_keeps_the_whole_symbol(symbol):
    assert clean_gene_symbol(symbol) == symbol
    assert clean_gene_symbol(f" {symbol}* (NM_000001.2) [x]") == symbol


@pytest.mark.parametrize("dash", ["\u2010", "\u2011", "\u2013"])
def test_typographic_hyphens_are_part_of_the_symbol(dash):
    assert clean_gene_symbol(f"GNAS{dash}AS1") == "GNAS-AS1"
    assert find_gene_symbols(f"NKX2{dash}5, PKD\u00ad1") == ["NKX2-5", "PKD1"]


@pytest.mark.parametrize(
    "text", ["", "A", "Gene", "disease", "alport-syndrom", "PKD1 PKD2", "GNAS-", "-AS1", "1ABC"]
)
def test_clean_rejects_what_is_not_one_symbol(text):
    assert clean_gene_symbol(text) == ""


def test_text_search_never_returns_a_part_of_a_symbol():
    assert find_gene_symbols(f"Genes: {', '.join(SPECIAL)}.") == SPECIAL
    # Longer than any symbol, or continued in lower case: no part is reported.
    assert find_gene_symbols("GNAS-AS1b GNAS-AS1_x GNAS-" + "A" * 20) == []
    assert find_gene_symbols("PKD1-related, non-PKD2 and PKHD1/UMOD") == [
        "PKD1",
        "PKD2",
        "PKHD1",
        "UMOD",
    ]


def test_method_suffix_is_removed_with_its_hyphen():
    assert filter_config.clean_gene_symbol("PKD1-MLPA") == "PKD1"
    assert filter_config.clean_gene_symbol("GNAS-AS1") == "GNAS-AS1"


def _items(tag):
    return "".join(f"<{tag}>{s}</{tag}>" for s in SPECIAL)


def _rows(css=""):
    return "".join(f"<tr class='{css}'><td>{s}</td><td>x</td></tr>" for s in SPECIAL)


@pytest.mark.parametrize(
    ("cls", "provider_id", "html"),
    [
        (
            BlueprintGeneticsScraper,
            "blueprint_genetics",
            f"<div class='panel-genes'><table><tr><th>Gene</th></tr>{_rows()}</table></div>",
        ),
        (BlueprintGeneticsScraper, "blueprint_genetics", f"<p>{', '.join(SPECIAL)}</p>"),
        (CentogeneScraper, "centogene", f"<div class='gene-list'>{', '.join(SPECIAL)}</div>"),
        (CentogeneScraper, "centogene", f"<p>this panel covers {', '.join(SPECIAL)}</p>"),
        (InvitaeScraper, "invitae", f"<meta name='genes' content='{','.join(SPECIAL)}'>"),
        (InvitaeScraper, "invitae", f"<table>{_rows()}</table>"),
        (InvitaeScraper, "invitae", f"<div class='gene-list'>{', '.join(SPECIAL)}</div>"),
        (MayoClinicScraper, "mayo_clinic", f"<p>x <em>{', '.join(SPECIAL)}</em></p>"),
        (
            MayoClinicScraper,
            "mayo_clinic",
            f"<p>hereditary kidney disease: {', '.join(SPECIAL)}</p>",
        ),
        (MayoClinicScraper, "mayo_clinic", f"<div>{', '.join(SPECIAL * 11)}</div>"),
        (MayoClinicScraper, "mayo_clinic", f"<table><tr>{_items('td')}</tr></table>"),
        (NateraScraper, "natera", f"<div class='gene-list'>{', '.join(SPECIAL)}</div>"),
        (NateraScraper, "natera", f"<dl>{_items('dt')}</dl>"),
        (NateraScraper, "natera", f"<p>the test includes {', '.join(SPECIAL)}</p>"),
    ],
)
def test_provider_page_yields_whole_symbols_only(make, cls, provider_id, html):
    scraper = make(cls, provider_id)
    # Blueprint names its parser after the sub-panel page.
    extract = getattr(scraper, "extract_genes_from_panel", None) or scraper.extract_genes
    assert sorted(extract(f"<html><body>{html}</body></html>")) == SPECIAL


def test_natera_api_rows_yield_whole_symbols_only(make):
    scraper = make(NateraScraper, "natera")
    html = f"<table>{_rows('title-row')}</table>"
    assert scraper.extract_genes_from_api_response(html) == SPECIAL


def test_mvz_takes_hyphenated_slugs_only_when_the_title_is_that_symbol(make):
    genes = [{"slug": s.lower(), "title": s, "uri": f"/genes/{s.lower()}/"} for s in SPECIAL]
    others = [
        {"slug": "alport-syndrom", "title": "Alport-Syndrom"},
        {"slug": "nephrotisches-syndrom"},
        {"slug": "panel00312", "title": "Nierenerkrankungen"},
        {"slug": "pkd1"},
    ]
    content = json.dumps({"genes": genes + others}, separators=(",", ":"))
    scraper = make(MVZMedicoverScraper, "mvz_medicover")
    assert scraper.extract_genes(content) == [*SPECIAL, "PKD1"]


@pytest.mark.parametrize(
    ("cls", "provider_id"), [(CentogeneScraper, "centogene"), (NateraScraper, "natera")]
)
def test_words_like_dna_do_not_hide_genes_that_start_with_them(make, cls, provider_id):
    html = "<p>gene test from DNA or RNA: DNAJB11, RNASEH2A</p>"
    assert sorted(make(cls, provider_id).extract_genes(html)) == ["DNAJB11", "RNASEH2A"]
