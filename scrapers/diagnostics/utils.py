"""Shared utilities for diagnostic panel scrapers."""

import json
import logging
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

class HGNCNormalizer:
    """Minimal HGNC normalization service with file-based caching."""

    BASE_URL = "https://rest.genenames.org"
    CACHE_DIR = Path("data/hgnc_cache")
    CACHE_TTL = 30 * 24 * 3600  # 30 days in seconds
    # Older entries are re-resolved: v1 could hold outages cached as not-found,
    # v1/v2 could hold an arbitrary pick (docs[0]) from an ambiguous prev/alias match;
    # v3 could hold withdrawn records and short-symbol alias matches.
    CACHE_VERSION = 4

    def __init__(self):
        """Initialize the HGNC normalizer."""
        self.cache_dir = self.CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.session_cache = {}  # In-memory cache for current session
        self.stats = {"api_calls": 0, "cache_hits": 0, "cache_misses": 0}

    def _get_cache_path(self, symbol: str) -> Path:
        """Get cache file path for a symbol."""
        clean_symbol = re.sub(r"[^A-Z0-9]", "_", symbol.upper())
        return self.cache_dir / f"{clean_symbol}.json"

    def _load_from_cache(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Load symbol data from cache if valid."""
        cache_path = self._get_cache_path(symbol)

        if cache_path.exists():
            try:
                with open(cache_path, "r") as f:
                    cached = json.load(f)

                # Check if cache is still valid
                cached_time = datetime.fromisoformat(cached["cached_at"])
                fresh = datetime.now() - cached_time < timedelta(seconds=self.CACHE_TTL)
                if fresh and cached.get("version") == self.CACHE_VERSION:
                    self.stats["cache_hits"] += 1
                    return cached["data"]
            except Exception as e:
                logger.debug(f"Cache read error for {symbol}: {e}")

        self.stats["cache_misses"] += 1
        return None

    def _save_to_cache(self, symbol: str, data: Dict[str, Any]):
        """Save symbol data to cache."""
        cache_path = self._get_cache_path(symbol)

        try:
            cache_data = {
                "symbol": symbol,
                "version": self.CACHE_VERSION,
                "data": data,
                "cached_at": datetime.now().isoformat()
            }
            with open(cache_path, "w") as f:
                json.dump(cache_data, f, indent=2)
        except Exception as e:
            logger.debug(f"Cache write error for {symbol}: {e}")

    def _make_request(self, endpoint: str) -> Optional[Dict[str, Any]]:
        """Make a request to HGNC API."""
        url = f"{self.BASE_URL}/{endpoint}"

        headers = {
            "Accept": "application/json",
            "User-Agent": "kidney-genetics-db/1.0"
        }

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                self.stats["api_calls"] += 1
                data = json.loads(response.read().decode("utf-8"))
                return data
        except Exception as e:
            logger.debug(f"HGNC API error for {url}: {e}")
            return None

    def normalize_symbol(self, symbol: str) -> Dict[str, Any]:
        """Normalize a single gene symbol.

        Args:
            symbol: Gene symbol to normalize

        Returns:
            Dict with hgnc_id, approved_symbol, and found status
        """
        if not symbol:
            return {"hgnc_id": None, "approved_symbol": symbol, "found": False}

        normalized = symbol.strip().upper()

        # Check session cache first
        if normalized in self.session_cache:
            return self.session_cache[normalized]

        # Check file cache
        cached = self._load_from_cache(normalized)
        if cached:
            self.session_cache[normalized] = cached
            return cached

        for endpoint, flag in (
            ("symbol", None),
            ("prev_symbol", "was_previous"),
            ("alias_symbol", "was_alias"),
        ):
            if flag == "was_alias" and len(normalized) <= 3:
                # Short page words (EN, II, CAP) hit unrelated aliases; too weak to trust.
                break
            quoted = urllib.parse.quote(normalized)
            # fetch (not search) returns full records, so status can be checked.
            response = self._make_request(f"fetch/{endpoint}/{quoted}")
            body = response.get("response") if isinstance(response, dict) else None
            if not isinstance(body, dict):
                # An outage is not "not found": never cache it, so a later run retries HGNC.
                logger.warning(f"HGNC unavailable for {symbol}; left unresolved")
                return {
                    "hgnc_id": None,
                    "approved_symbol": symbol,
                    "found": False,
                    "hgnc_unavailable": True,
                }
            # Withdrawn entries (e.g. ACMG, IV) still match; only Approved records count.
            docs = [d for d in body.get("docs") or [] if d.get("status") == "Approved"]
            if len(docs) > 1:
                # Several genes share this prev/alias symbol: picking one is a guess.
                logger.warning(f"Ambiguous HGNC {endpoint} match: {symbol} unresolved")
                result = {
                    "hgnc_id": None,
                    "approved_symbol": symbol,
                    "found": False,
                    "ambiguous": True,
                    "candidates": sorted(d.get("hgnc_id") or "" for d in docs),
                }
                self._save_to_cache(normalized, result)
                self.session_cache[normalized] = result
                return result
            if docs:
                doc = docs[0]
                result = {
                    "hgnc_id": doc.get("hgnc_id"),
                    "approved_symbol": doc.get("symbol", symbol),
                    "found": True,
                }
                if flag:
                    result[flag] = True
                self._save_to_cache(normalized, result)
                self.session_cache[normalized] = result
                return result

        # Not found (every lookup succeeded with no candidates) - cache negative result
        result = {"hgnc_id": None, "approved_symbol": symbol, "found": False}
        self._save_to_cache(normalized, result)
        self.session_cache[normalized] = result
        return result

    def normalize_batch(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Normalize a batch of gene symbols.

        Args:
            symbols: List of gene symbols

        Returns:
            Dict mapping original symbols to normalization results
        """
        results = {}

        for symbol in symbols:
            if symbol:
                results[symbol] = self.normalize_symbol(symbol)
            else:
                results[symbol] = {"hgnc_id": None, "approved_symbol": symbol, "found": False}

        return results

    def get_stats(self) -> Dict[str, int]:
        """Get normalization statistics."""
        return self.stats.copy()

# Global normalizer instance
_normalizer = None

def get_hgnc_normalizer() -> HGNCNormalizer:
    """Get or create the global HGNC normalizer instance."""
    global _normalizer
    if _normalizer is None:
        _normalizer = HGNCNormalizer()
    return _normalizer

def normalization_status(result: Dict[str, Any]) -> str:
    """Output status for a normalize_symbol result."""
    if result.get("found"):
        return "normalized"
    if result.get("ambiguous"):
        return "ambiguous"
    if result.get("hgnc_unavailable"):
        return "hgnc_unavailable"
    return "not_found"


def resolve_hgnc_symbol(symbol: str) -> Optional[Dict[str, Any]]:
    """Resolve a gene symbol to HGNC data.

    This is a compatibility wrapper for the new HGNC normalizer.

    Args:
        symbol: Gene symbol to resolve

    Returns:
        Dict with hgnc_id and approved_symbol, or None if not found
    """
    try:
        normalizer = get_hgnc_normalizer()
        result = normalizer.normalize_symbol(symbol)

        if result.get("found"):
            return {
                "hgnc_id": result.get("hgnc_id"),
                "approved_symbol": result.get("approved_symbol")
            }
        else:
            # Return original symbol if not found in HGNC
            return {"hgnc_id": None, "approved_symbol": symbol.upper()}
    except Exception as e:
        logger.error(f"Error resolving HGNC symbol {symbol}: {e}")
        return None

# A symbol without a hyphen. Lower case is only allowed in "orf" (C8orf37), so that
# ordinary words of a page are not taken for genes.
_BASE = r"(?:C(?:\d+|X|Y)orf\d+|[A-Z][A-Z0-9]+)"
_SYMBOL_ONLY = re.compile(rf"{_BASE}(?:-[A-Z0-9]+)*")

# In free text a hyphen also joins two genes (COL4A3-COL4A5) or words (NGS-PANEL), so
# there it belongs to the symbol only in the shapes HGNC uses: MT-TL1, HLA-DRB1,
# TRA-AGC1-1, and a part that is a number (NKX2-5) or a transcript type (GNAS-AS1).
_TRANSCRIPT = r"(?:AS|IT|OT|DT)\d*(?![A-Z0-9])"
_END = r"(?![A-Za-z0-9_])"
_SYMBOL_IN_TEXT = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?<!\b[A-Z]-)"  # "MAIL" in "E-MAIL"
    rf"(?!(?<=-){_TRANSCRIPT})"  # "AS1" cut from "x-AS1" is no symbol
    rf"(?:(?:MT|HLA)-[A-Z0-9]+|TR[A-Z]-[A-Z]{{3}}\d+-\d+|{_BASE}){_END}"
    rf"(?:-(?:\d[A-Z0-9]*|{_TRANSCRIPT}){_END})*"
    # "GNAS" in "GNAS-AS1" or "GNAS-AS1b" is another gene; in "GNAS-related" it is not.
    rf"(?!-(?:\d|{_TRANSCRIPT}))"
)
# Typographic hyphens, dashes and minus to "-"; soft hyphen, zero-width space and BOM to
# nothing.
_HYPHENS = str.maketrans(
    {
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63\uff0d", "-"),
        **dict.fromkeys("\u00ad\u200b\ufeff", ""),
    }
)


def drop_footnote_marks(soup: Any) -> None:
    """Remove superscript footnote marks from a parsed page, in place.

    ``get_text()`` would join PKD1<sup>1</sup> to PKD11, which is not the listed gene.
    Other superscripts, such as a gene or the rest of the page after an unclosed tag, are
    kept and only set apart with spaces.

    Args:
        soup: BeautifulSoup document
    """
    for mark in soup.find_all("sup"):
        text = mark.get_text()
        has_gene = any(re.search(r"\d", symbol) for symbol in find_gene_symbols(text))
        if len(text.strip()) <= 5 and not has_gene:
            mark.replace_with(" ")
        else:
            mark.insert_before(" ")
            mark.insert_after(" ")


def clean_gene_symbol(symbol: str) -> str:
    """Clean a gene symbol by removing special characters and annotations.

    Args:
        symbol: Raw gene symbol from source

    Returns:
        Cleaned gene symbol, or "" if the text is not one gene symbol
    """
    symbol = symbol.translate(_HYPHENS)
    # Remove common annotations
    symbol = re.sub(r"\[.*?\]", "", symbol)  # Remove bracketed content
    symbol = re.sub(r"\(.*?\)", "", symbol)  # Remove parenthetical content
    symbol = symbol.replace("*", "").replace("#", "").replace(".", "")
    symbol = symbol.strip()

    # A suffix is part of the symbol: GNAS-AS1 is another gene than GNAS.
    return symbol if _SYMBOL_ONLY.fullmatch(symbol) else ""


def find_gene_symbols(text: str) -> List[str]:
    """Find the strings in free text that look like gene symbols.

    Genes joined by a hyphen are returned separately. That includes read-through genes
    named after two others (INS-IGF2), which text alone cannot tell from a pair.

    Args:
        text: Page text

    Returns:
        Candidates of 2 to 15 characters, in order of appearance
    """
    found = _SYMBOL_IN_TEXT.findall(text.translate(_HYPHENS))
    return [symbol for symbol in found if len(symbol) <= 15]


def normalize_panel_name(name: str) -> str:
    """Normalize panel name for consistency.

    Args:
        name: Raw panel name

    Returns:
        Normalized panel name
    """
    # Remove extra whitespace
    name = " ".join(name.split())

    # Standardize common terms
    replacements = {
        "NGS": "Next Generation Sequencing",
        "WES": "Whole Exome Sequencing",
        "WGS": "Whole Genome Sequencing",
        "&": "and",
    }

    for old, new in replacements.items():
        name = name.replace(old, new)

    return name.strip()
