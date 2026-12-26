"""Vectorised one-sided Fisher p-values and odds ratios equal scipy.stats.fisher_exact."""

import random

import numpy as np
import pytest
from scipy.stats import fisher_exact

from app.services.enrichment_service import EnrichmentService, fisher_greater

EDGE_CASES = [
    (1, 0, 0, 0),  # universe of one gene
    (3, 0, 0, 7),  # term and cluster coincide: infinite odds ratio
    (3, 0, 2, 5),  # every cluster gene has the term: infinite
    (3, 4, 0, 5),  # every term gene is in the cluster: infinite
    (3, 0, 4, 0),  # term is the whole universe: undefined
    (3, 4, 0, 0),  # cluster is the whole universe: undefined
    (3, 4, 5, 0),  # odds ratio zero
    (400, 100, 5, 4495),  # p-value underflows
]


def _random_tables(n: int) -> list[tuple[int, int, int, int]]:
    rng = random.Random(0)
    tables = []
    for _ in range(n):
        universe = rng.randint(1, 5000)
        cluster, term = rng.randint(1, universe), rng.randint(1, universe)
        low = max(1, cluster + term - universe)
        a = rng.randint(low, min(cluster, term))
        tables.append((a, cluster - a, term - a, universe - cluster - term + a))
    return tables


@pytest.mark.unit
def test_p_values_are_identical_to_fisher_exact():
    tables = EDGE_CASES + _random_tables(2000)
    expected = [fisher_exact([[a, b], [c, d]], "greater").pvalue for a, b, c, d in tables]
    assert fisher_greater(tables) == expected
    assert fisher_greater([]) == []


@pytest.mark.unit
@pytest.mark.parametrize("table", EDGE_CASES + _random_tables(50))
def test_results_match_per_term_fisher_exact(table):
    a, b, c, d = table
    genes = [f"G{i}" for i in range(a + b + c + d)]
    cluster = set(genes[: a + b])
    term = set(genes[:a]) | set(genes[a + b : a + b + c])

    (result,) = EnrichmentService._hpo_fisher_tests(cluster, {"HP:T": term}, len(genes))

    odds_ratio, p_value = fisher_exact([[a, b], [c, d]], "greater")
    expected_odds = 0.0 if np.isnan(odds_ratio) else 1000.0 if np.isinf(odds_ratio) else odds_ratio
    assert result["p_value"] == p_value
    assert result["odds_ratio"] == expected_odds
    assert (result["gene_count"], result["cluster_size"], result["background_count"]) == (
        a,
        a + b,
        a + c,
    )
