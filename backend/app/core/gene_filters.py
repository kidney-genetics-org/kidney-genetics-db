"""
Centralized gene filtering logic.

Provides consistent filtering across all endpoints that return gene counts or gene lists.
Ensures dashboard statistics, gene lists, and all other endpoints respect the same
filtering configuration without requiring manual coordination.
"""

from app.core.datasource_config import API_DEFAULTS_CONFIG


def should_hide_zero_scores(explicit_value: bool | None = None) -> bool:
    """
    Determine whether to hide genes with evidence_score=0.

    Args:
        explicit_value: If provided, uses this value. If None, uses config default.

    Returns:
        True if zero-score genes should be hidden
    """
    if explicit_value is not None:
        return explicit_value

    result = API_DEFAULTS_CONFIG.get("hide_zero_scores", True)
    return bool(result)


def get_gene_evidence_filter_join(hide_zero_scores: bool | None = None) -> tuple[str, str]:
    """
    Get JOIN and WHERE clauses for filtering genes via gene_evidence table.

    Use this when querying gene_evidence table directly and need to respect score filter.

    Args:
        hide_zero_scores: If provided, overrides config default

    Returns:
        Tuple of (join_clause, where_clause)
        - join_clause: SQL to join with gene_scores
        - where_clause: SQL WHERE condition for filtering
    """
    if should_hide_zero_scores(hide_zero_scores):
        return (
            "INNER JOIN gene_scores gs ON gs.gene_id = gene_evidence.gene_id",
            "gs.percentage_score > 0",
        )
    return ("", "1=1")


def count_filtered_genes_from_evidence_sql() -> str:
    """
    Get SQL query to count unique genes from gene_evidence table.

    Returns:
        Complete SQL query that counts genes from evidence table with filtering
    """
    if should_hide_zero_scores():
        return """
            SELECT COUNT(DISTINCT ge.gene_id)
            FROM gene_evidence ge
            INNER JOIN gene_scores gs ON gs.gene_id = ge.gene_id
            WHERE gs.percentage_score > 0
        """
    return """
        SELECT COUNT(DISTINCT gene_id)
        FROM gene_evidence
    """
