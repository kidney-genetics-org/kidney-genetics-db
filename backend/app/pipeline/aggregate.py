"""
Evidence aggregation module

Combines evidence from multiple sources and creates curation records.
Scoring is handled by PostgreSQL views, not Python code.
"""

from collections.abc import Sequence
from datetime import datetime, timezone
from itertools import groupby
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.gene import GeneCuration, GeneEvidence

logger = get_logger(__name__)


def update_all_curations(db: Session) -> dict[str, Any]:
    """
    Update gene curations with aggregated evidence data.

    NOTE: Evidence scoring is handled by PostgreSQL views, not this function.
    This function only aggregates evidence metadata.

    Args:
        db: Database session

    Returns:
        Statistics about the update
    """
    logger.sync_info("Starting gene curation update (evidence aggregation only)")

    genes_processed = 0
    curations_created = 0
    curations_updated = 0
    curations_deleted = 0
    started_at = datetime.now(timezone.utc)

    # Three queries in total instead of two per gene
    # Curations whose gene still has evidence are taken out below; the rest are orphans
    curations = {c.gene_id: c for c in db.query(GeneCuration)}
    # Mirror the score the views compute; without it every curation scored 0 (#366)
    scores = dict(db.execute(text("SELECT gene_id, percentage_score FROM gene_scores")).all())

    # Streamed: all evidence_data at once (PubTator mentions, provider panels) costs hundreds of MB
    evidence_rows = db.execute(
        select(GeneEvidence.gene_id, GeneEvidence.source_name, GeneEvidence.evidence_data)
        .order_by(GeneEvidence.gene_id, GeneEvidence.id)
        .execution_options(yield_per=500)
    )
    for gene_id, evidence_records in groupby(evidence_rows, key=lambda row: row.gene_id):
        genes_processed += 1

        # Aggregate evidence metadata
        evidence_data = _aggregate_evidence_metadata(list(evidence_records))
        evidence_data["evidence_score"] = float(scores.get(gene_id) or 0.0)

        # Get or create curation record
        curation = curations.pop(gene_id, None)

        if curation:
            # Update existing curation
            _update_curation_with_evidence(curation, evidence_data)
            curations_updated += 1
        else:
            # Create new curation
            curation = GeneCuration(gene_id=gene_id, **evidence_data)
            db.add(curation)
            curations_created += 1

    # Remove orphan curation rows whose gene no longer has any evidence
    for curation in curations.values():
        db.delete(curation)
        curations_deleted += 1

    db.commit()

    completed_at = datetime.now(timezone.utc)
    duration = (completed_at - started_at).total_seconds()

    logger.sync_info(
        "Curation update complete",
        curations_created=curations_created,
        curations_updated=curations_updated,
        curations_deleted=curations_deleted,
        duration_seconds=duration,
    )

    return {
        "genes_processed": genes_processed,
        "curations_created": curations_created,
        "curations_updated": curations_updated,
        "curations_deleted": curations_deleted,
        # Text, because the pipeline run stores these stats as JSON
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "duration": duration,
    }


def _aggregate_evidence_metadata(evidence_records: Sequence[Any]) -> dict[str, Any]:
    """
    Aggregate evidence metadata from all sources for a gene.

    NOTE: This does NOT calculate scores - that's handled by PostgreSQL views.

    Args:
        evidence_records: The gene's evidence rows (source_name and evidence_data)

    Returns:
        Dictionary with aggregated metadata
    """
    # Count evidence by source
    evidence_count = len(evidence_records)
    source_count = len({record.source_name for record in evidence_records})

    # Aggregate arrays from each source
    panelapp_panels: list[Any] = []
    diagnostic_panels: list[str] = []
    literature_refs: list[str] = []
    hpo_terms: list[str] = []
    pubtator_pmids: list[Any] = []
    omim_data: dict[str, Any] = {}
    clinvar_data: dict[str, Any] = {}

    for evidence in evidence_records:
        evidence_data = evidence.evidence_data or {}

        if evidence.source_name == "PanelApp":
            panelapp_panels.extend(evidence_data.get("panels", []))

        elif evidence.source_name == "DiagnosticPanels":
            for panel in evidence_data.get("panels", []):
                if panel:
                    diagnostic_panels.append(str(panel))

        elif evidence.source_name == "Literature":
            for ref in evidence_data.get("publications") or evidence_data.get("references") or []:
                if ref:
                    literature_refs.append(str(ref))

        elif evidence.source_name == "HPO":
            raw_terms = evidence_data.get("hpo_terms") or evidence_data.get("phenotypes") or []
            for term in raw_terms:
                if isinstance(term, dict):
                    term_id = term.get("id")
                    if term_id:
                        hpo_terms.append(str(term_id))
                elif term:
                    hpo_terms.append(str(term))

        elif evidence.source_name == "PubTator":
            pubtator_pmids.extend(evidence_data.get("pmids", []))

        elif evidence.source_name == "ClinVar":
            clinvar_data.update(evidence_data)

    # Remove duplicates for simple lists
    unique_diagnostic_panels = sorted(set(diagnostic_panels)) if diagnostic_panels else []
    unique_literature_refs = sorted(set(literature_refs)) if literature_refs else []
    unique_hpo_terms = sorted(set(hpo_terms)) if hpo_terms else []
    unique_pubtator_pmids = list(set(pubtator_pmids)) if pubtator_pmids else []

    # For panels (list of dicts), convert to strings for storage
    # Format: "PanelName (ID:version)"
    unique_panels = []
    seen_panels = set()
    for panel in panelapp_panels:
        if isinstance(panel, dict):
            panel_str = f"{panel.get('name', 'Unknown')} (ID:{panel.get('id', '?')} v{panel.get('version', '?')})"
        else:
            panel_str = str(panel)
        if panel_str not in seen_panels:
            seen_panels.add(panel_str)
            unique_panels.append(panel_str)

    return {
        "evidence_count": evidence_count,
        "source_count": source_count,
        "panelapp_panels": unique_panels,
        "diagnostic_panels": unique_diagnostic_panels,
        "literature_refs": unique_literature_refs,
        "hpo_terms": unique_hpo_terms,
        "pubtator_pmids": unique_pubtator_pmids,
        "omim_data": omim_data,
        "clinvar_data": clinvar_data,
        "classification": None,  # Will be set by curation workflow
    }


def _update_curation_with_evidence(curation: GeneCuration, evidence_data: dict[str, Any]) -> None:
    """
    Update existing curation record with new evidence data.

    Args:
        curation: Existing curation record
        evidence_data: New evidence data to merge
    """
    # Update metadata (preserve existing classification if any)
    existing_classification = curation.classification

    for key, value in evidence_data.items():
        if key != "classification" or existing_classification is None:
            setattr(curation, key, value)

    # Preserve manual classification if it exists
    if existing_classification:
        curation.classification = existing_classification

    curation.updated_at = datetime.now(timezone.utc)
