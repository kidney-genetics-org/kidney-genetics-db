"""Workflow rules for expert-reviewed gene-disease associations (#26).

draft -> in_review -> published. Only the author edits or submits a draft; a
different curator/admin publishes or returns a record to draft. Gene Curator imports
(#448) are authored by the inactive import account: any curator may submit and publish
an unchanged one (Gene Curator's review covers it); editing one makes the editor its
author, so a different curator must then review it. Published
records are immutable until a reviewer returns them to draft. An AI-approved import (#639) is
published on import; a human publishing it, or confirming it via human_review, is its human
review. Every action
appends the resulting record to gene_disease_association_events.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import case, exists, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, contains_eager, selectinload

from app.core.exceptions import PermissionDeniedError, ResourceConflictError
from app.core.exceptions import ValidationError as DomainValidationError
from app.crud.gene import gene_crud
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene import Gene
from app.models.gene_disease_association import EVIDENCE_STRENGTHS, MOI_TERMS
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.gene_disease_association import GeneNoAssociationAssessment as Assessment
from app.models.user import User
from app.schemas.gene_disease_association import (
    AssociationCreate,
    AssociationUpdate,
    ReviewDecision,
    check_citations,
    check_classification,
    check_odds_ratio,
    check_provenance,
    check_risk_allele,
)


def to_response(record: GDA) -> dict[str, Any]:
    data = {c.name: getattr(record, c.name) for c in GDA.__table__.columns}
    data["gene_symbol"] = record.gene.approved_symbol
    data["moi_label"] = MOI_TERMS.get(record.moi) if record.moi else None
    data["imported_unclaimed"] = unclaimed_import(record)
    reviewer = record.human_reviewer
    if reviewer and reviewer.display_consent:
        data["human_reviewer_name"] = reviewer.full_name or reviewer.username
        data["human_reviewer_orcid"] = reviewer.orcid
        data["human_reviewer_affiliation"] = reviewer.affiliation
    else:
        data["human_reviewer_name"] = None
        data["human_reviewer_orcid"] = None
        data["human_reviewer_affiliation"] = None
    return data


# Higher is stronger, so "desc" lists the strongest classification first
_STRENGTH_RANK = case(
    {s: len(EVIDENCE_STRENGTHS) - i for i, s in enumerate(EVIDENCE_STRENGTHS)},
    value=GDA.evidence_strength,
)
SORT_KEYS: dict[str, Any] = {
    "gene": Gene.approved_symbol,
    "disease": func.lower(GDA.disease_name),
    "classification": _STRENGTH_RANK,
    "points": GDA.scores["total"].as_float(),
    "published": GDA.published_at,
    "updated": GDA.updated_at,
}


def list_records(
    db: Session,
    *,
    published_only: bool,
    gene_symbol: str | None,
    status: str | None,
    limit: int | None,
    offset: int,
    q: str | None = None,
    pending_human: bool = False,
    evidence_strength: list[str] | None = None,
    sort_by: str = "gene",
    sort_order: str = "asc",
) -> tuple[list[GDA], int]:
    query = db.query(GDA).join(Gene, GDA.gene_id == Gene.id)
    if published_only:
        query = query.filter(GDA.status == "published")
    elif status:
        query = query.filter(GDA.status == status)
    if pending_human:  # published on an AI approval alone, awaiting a human (#639)
        query = query.filter(
            GDA.status == "published", GDA.approval_kind == "ai", GDA.human_reviewed_at.is_(None)
        )
    if gene_symbol:
        query = query.filter(func.upper(Gene.approved_symbol) == gene_symbol.upper())
    if q := (q or "").strip():
        query = query.filter(
            or_(
                Gene.approved_symbol.istartswith(q, autoescape=True),
                GDA.disease_id.istartswith(q, autoescape=True),
                GDA.disease_name.icontains(q, autoescape=True),
            )
        )
    if evidence_strength:
        query = query.filter(GDA.evidence_strength.in_(evidence_strength))
    total = query.count()
    key = SORT_KEYS[sort_by]
    key = (key.desc() if sort_order == "desc" else key.asc()).nulls_last()
    rows = (
        query.options(
            contains_eager(GDA.gene), selectinload(GDA.curator), selectinload(GDA.human_reviewer)
        )
        # Mendelian before susceptibility so a page splits into the view's two tables;
        # id makes the order total, so offset pages never repeat or skip a record
        .order_by(GDA.relationship_type, key, Gene.approved_symbol, GDA.disease_id, GDA.id)
        .limit(limit)
        .offset(offset)
        .all()
    )
    return rows, total


def published_context(db: Session, rows: list[GDA]) -> dict[int, dict[str, Any]]:
    """Per record: the gene's published association count, and the other genes whose published
    susceptibility records name the same risk allele, so shared evidence is counted once (#539)."""
    published = GDA.status == "published"
    counts = dict(
        db.query(GDA.gene_id, func.count())
        .filter(published, GDA.gene_id.in_({r.gene_id for r in rows}))
        .group_by(GDA.gene_id)
        .all()
    )
    allele = func.lower(func.trim(GDA.risk_allele))
    keys = {
        r.risk_allele.strip().lower()
        for r in rows
        if r.relationship_type == "susceptibility" and r.risk_allele
    }
    genes: dict[str, set[str]] = {}
    if keys:
        for key, symbol in (
            db.query(allele, Gene.approved_symbol)
            .join(Gene, GDA.gene_id == Gene.id)
            .filter(published, GDA.relationship_type == "susceptibility", allele.in_(keys))
            .distinct()
        ):
            genes.setdefault(key, set()).add(symbol)
    return {
        r.id: {
            "gene_association_count": counts.get(r.gene_id, 0),
            "shared_risk_allele_genes": sorted(
                genes.get((r.risk_allele or "").strip().lower(), set()) - {r.gene.approved_symbol}
            )
            if r.relationship_type == "susceptibility"
            else [],
        }
        for r in rows
    }


def no_association(db: Session, gene_symbol: str) -> dict[str, Any] | None:
    """The gene's active "no primary kidney association" assessment (#535), unless the gene has
    a published association: a real association always takes precedence."""
    gene = func.upper(Gene.approved_symbol) == gene_symbol.upper()
    published = db.query(GDA.id).join(Gene, GDA.gene_id == Gene.id)
    if published.filter(gene, GDA.status == "published").first():
        return None
    row = (
        db.query(Assessment)
        .join(Gene, Assessment.gene_id == Gene.id)
        .options(contains_eager(Assessment.gene))
        .filter(gene, Assessment.status == "active")
        .first()
    )
    return None if row is None else assessment_to_response(row)


def assessment_to_response(row: Assessment) -> dict[str, Any]:
    data = {c.name: getattr(row, c.name) for c in Assessment.__table__.columns}
    return data | {"gene_symbol": row.gene.approved_symbol}


def _locked(db: Session, record_id: int) -> GDA:
    record = db.query(GDA).filter(GDA.id == record_id).with_for_update().first()
    if record is None:
        raise HTTPException(status_code=404, detail="Association not found")
    return record


def _require_status(record: GDA, *allowed: str) -> None:
    if record.status not in allowed:
        raise ResourceConflictError(
            "Association", f"status is '{record.status}', expected {' or '.join(allowed)}"
        )


IMPORT_USERNAME = "gene-curator-import"  # non-login author of Gene Curator imports (#448)


def unclaimed_import(record: GDA) -> bool:
    """A Gene Curator import no KGDB curator has edited yet (still the import account's)."""
    return record.curator.username == IMPORT_USERNAME and not record.curator.is_active


def _require_author(record: GDA, user: User) -> None:
    if record.curator_id != user.id and not unclaimed_import(record):
        raise PermissionDeniedError("record author", "editing or submitting this association")


def _require_reviewer(record: GDA, user: User) -> None:
    if record.curator_id == user.id:
        raise PermissionDeniedError("a reviewer other than the author", "reviewing this record")


def _require_seen(record: GDA, decision: ReviewDecision) -> None:
    # The reviewer must decide on the version they read, not one changed since (four eyes)
    if record.updated_at != decision.expected_updated_at:
        raise ResourceConflictError(
            "Association", "the record changed since you loaded it; reload and review it again"
        )


# Who made or approved a curation elsewhere, and where: a reviewer signs off on the content,
# not on these. Every other field counts as reviewed.
BOOKKEEPING_FIELDS = frozenset(
    {"external_url", "external_curator", "external_reviewer", "ai_agents", "approval_model"}
)


def _content(value: Any) -> Any:
    """A JSON value without its empty parts: a missing key, null, [] and {} say the same."""
    if isinstance(value, dict):
        kept = {k: c for k, v in value.items() if (c := _content(v)) is not None}
        return kept or None
    if isinstance(value, list):
        return [_content(v) for v in value] or None
    return value


def changed_fields(record: GDA, values: dict[str, Any]) -> set[str]:
    return {k for k, v in values.items() if _content(getattr(record, k)) != _content(v)}


def restart_review(record: GDA) -> None:
    """The reviewed content changed: an expert sign-off or discussion covers the old version only."""
    record.human_reviewed_at = record.human_reviewer_id = None
    record.review_state = None


# In a reviewer's hands: assigned and not yet decided
UNDER_REVIEW = (
    GDA.status == "published",
    GDA.approval_kind == "ai",
    GDA.human_reviewed_at.is_(None),
    GDA.review_state == "in_review",
)


def _close_finished_assignment(db: Session, record: GDA) -> None:
    """Close the gene's open review assignment once none of its records is under review.

    Called for every logged transition, so a record cannot leave the review (reviewed by a
    curator, re-imported, returned to draft) and leave the reviewer with a gene they can no
    longer submit. Locks records before assignments, as every caller must.
    """
    if record.review_state == "in_review" and record.status == "published":
        return
    assignment = (
        db.query(ReviewAssignment)
        .filter(ReviewAssignment.gene_id == record.gene_id, ReviewAssignment.state == "assigned")
        .with_for_update()
        .first()
    )
    if assignment is None:
        return
    if db.query(exists().where(GDA.gene_id == record.gene_id, *UNDER_REVIEW)).scalar():
        return
    reviewed = db.query(exists().where(GdaReview.assignment_id == assignment.id)).scalar()
    assignment.state = "completed" if reviewed else "withdrawn"
    assignment.completed_at = datetime.now(UTC)
    db.flush()


def _log(
    db: Session, record: GDA, action: str, user: User | None, reason: str | None = None
) -> None:
    """Stamp the new version, append the record as it is now to the event trace, and close the
    gene's review assignment if this was its last record under review. No user: a system action."""
    # Wall clock, not now(): updated_at is the version a reviewer confirms (_require_seen)
    record.updated_at = datetime.now(UTC)
    db.flush()
    db.execute(
        text(
            "INSERT INTO gene_disease_association_events (association_id, action, user_id, reason,"
            " snapshot) SELECT id, :action, :user_id, :reason, to_jsonb(g) FROM gene_disease_associations g"
            " WHERE id = :id"
        ),
        {
            "id": record.id,
            "action": action,
            "user_id": user.id if user else None,
            "reason": reason,
        },
    )
    _close_finished_assignment(db, record)


def same_entity(query: Any, record: Any) -> Any:
    """Filter to the record's entity: gene + disease + MOI + relationship type + risk allele,
    NULLs equal (uq_gda_entity)."""

    def eq(column: Any, value: Any) -> Any:
        return column.is_(None) if value is None else column == value

    return query.filter(
        GDA.gene_id == record.gene_id,
        GDA.disease_id == record.disease_id,
        eq(GDA.moi, record.moi),
        GDA.relationship_type == record.relationship_type,
        eq(GDA.risk_allele, record.risk_allele),
    )


def _ensure_unique(db: Session, record: GDA) -> None:
    """Gene + disease + MOI (NULL MOIs equal) + relationship type and source + external_id
    identify one record."""
    query = same_entity(db.query(GDA.id), record)
    if record.id is not None:
        query = query.filter(GDA.id != record.id)
    if query.first():
        raise ResourceConflictError("Association", _duplicate(record))
    if record.external_id is not None:
        query = db.query(GDA.id).filter(
            GDA.source == record.source, GDA.external_id == record.external_id
        )
        if record.id is not None:
            query = query.filter(GDA.id != record.id)
        if query.first():
            raise ResourceConflictError(
                "Association", f"{record.source} record {record.external_id} is already imported"
            )


def _duplicate(record: GDA) -> str:
    moi = f" with MOI {record.moi}" if record.moi else " without an MOI"
    allele = f" (risk allele {record.risk_allele})" if record.risk_allele else ""
    return (
        f"{record.disease_id}{moi}{allele} is already recorded for gene as "
        f"{record.relationship_type}"
    )


def _commit_unique(db: Session, record: GDA, action: str, user: User) -> None:
    """Log and commit; a concurrent duplicate that passed _ensure_unique hits the unique key."""
    message = _duplicate(record)
    try:
        _log(db, record, action, user)
        db.commit()
    except IntegrityError as e:
        db.rollback()
        if "uq_gda" not in str(e):  # only a unique key is a duplicate; re-raise check failures
            raise
        raise ResourceConflictError("Association", message) from e


def create(db: Session, payload: AssociationCreate, user: User) -> GDA:
    gene = gene_crud.get_by_symbol(db, payload.gene_symbol)
    if gene is None:
        raise DomainValidationError("gene_symbol", f"unknown gene '{payload.gene_symbol}'")
    record = GDA(
        gene_id=gene.id,
        curator_id=user.id,
        status="draft",
        # mode="json": diagnostics dates must be JSON-serialisable for JSONB
        **payload.model_dump(mode="json", exclude={"gene_symbol"}),
    )
    with db.no_autoflush:  # the new record must not match itself
        _ensure_unique(db, record)
    db.add(record)
    _commit_unique(db, record, "create", user)
    db.refresh(record)
    return record


def update(db: Session, record_id: int, payload: AssociationUpdate, user: User) -> GDA:
    record = _locked(db, record_id)
    _require_author(record, user)
    _require_status(record, "draft")
    # Only the fields sent, but each whole: exclude_unset would also drop nested keys
    full = payload.model_dump(mode="json")
    changes = {k: full[k] for k in payload.model_fields_set}
    if changed_fields(record, changes) - BOOKKEEPING_FIELDS:
        restart_review(record)
    for key, value in changes.items():
        setattr(record, key, value)
    record.curator_id = user.id  # editing takes over an import (#448); no-op for the author
    if record.reviewer_id == user.id:  # they returned the import and now author it themselves
        record.reviewer_id = record.reviewed_at = None
    # A PATCH may change one side only (e.g. relationship_type): check the merged record
    try:
        check_classification(record.relationship_type, record.evidence_strength)
        check_provenance(record.source, record.external_id, record.external_url)
        check_citations(record.citations, record.adopted_clingen, record.methodology)
        check_risk_allele(record.relationship_type, record.risk_allele)
        check_odds_ratio(
            record.relationship_type,
            record.odds_ratio,
            record.odds_ratio_ci_low,
            record.odds_ratio_ci_high,
        )
    except ValueError as e:
        db.rollback()
        raise DomainValidationError("association", str(e)) from e
    with db.no_autoflush:
        _ensure_unique(db, record)
    _commit_unique(db, record, "update", user)
    db.refresh(record)
    return record


def submit(db: Session, record_id: int, user: User) -> GDA:
    record = _locked(db, record_id)
    _require_author(record, user)
    _require_status(record, "draft")
    record.status = "in_review"
    record.submitted_at = datetime.now(UTC)
    _log(db, record, "submit", user)
    db.commit()
    db.refresh(record)
    return record


def publish(db: Session, record_id: int, decision: ReviewDecision, user: User) -> GDA:
    record = _locked(db, record_id)
    _require_status(record, "in_review")
    _require_reviewer(record, user)
    _require_seen(record, decision)
    now = datetime.now(UTC)
    record.status = "published"
    record.reviewer_id = user.id
    record.reviewed_at = now
    record.published_at = now
    # SysNDD invariant: publishing a re-saved AI draft never auto-marks it human-reviewed
    _log(db, record, "publish", user)
    db.commit()
    db.refresh(record)
    return record


def return_to_draft(db: Session, record_id: int, decision: ReviewDecision, user: User) -> GDA:
    record = _locked(db, record_id)
    _require_status(record, "in_review", "published")
    _require_reviewer(record, user)
    _require_seen(record, decision)
    record.status = "draft"
    record.reviewer_id = user.id
    record.reviewed_at = datetime.now(UTC)
    record.submitted_at = None
    record.published_at = None
    if record.review_state == "in_review":  # back to the pool once it is published again
        record.review_state = None
    _log(db, record, "return", user)
    db.commit()
    db.refresh(record)
    return record


def human_review(db: Session, record_id: int, decision: ReviewDecision, user: User) -> GDA:
    """A KGDB curator confirms a published AI-approved Gene Curator import as it stands (#639)."""
    record = _locked(db, record_id)
    _require_status(record, "published")
    if record.approval_kind != "ai" or record.human_reviewed_at is not None:
        raise ResourceConflictError("Association", "not an AI-approved record pending human review")
    if user.username == IMPORT_USERNAME:
        raise PermissionDeniedError("a KGDB curator", "human review")
    _require_reviewer(record, user)
    _require_seen(record, decision)
    record.human_reviewed_at, record.human_reviewer_id = datetime.now(UTC), user.id
    record.review_state = None
    _log(db, record, "human_review", user)
    db.commit()
    db.refresh(record)
    return record
