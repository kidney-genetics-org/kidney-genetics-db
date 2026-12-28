"""Expert review workflow: batch assignment, review submission, queue, and admin overview."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import DateTime, column, exists, func, or_, table, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.exceptions import PermissionDeniedError, ResourceConflictError
from app.core.exceptions import ValidationError as DomainValidationError
from app.core.logging import get_logger
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene import Gene
from app.models.gene_disease_association import CLINICAL_GROUPS
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.gene_disease_association import GeneDiseaseAssociationEvent as Event
from app.models.user import REVIEWER_ROLES, User
from app.schemas.expert_review import (
    AdminGroupRow,
    AdminReviewOverviewResponse,
    AdminReviewStats,
    AssignGenesRequest,
    BatchAssignResponse,
    ExistingReviewSummary,
    GeneReviewContextResponse,
    MyQueueResponse,
    NeedsAttentionItem,
    OpenAssignmentItem,
    QueueAssociationItem,
    QueueGeneRow,
    ReleaseAssignmentRequest,
    ReleaseAssignmentResponse,
    ReviewChecks,
    SubmitReviewRequest,
    SubmittedReviewResponse,
)
from app.schemas.gene_disease_association import ReviewDecision
from app.services import gene_disease_association_service as gda_service
from app.services.gene_curator_import import METADATA

logger = get_logger(__name__)

BATCH_SIZE = 10
BATCH_DUE_DAYS = 21

# Decision on a record -> its new review_state and the event logged for a first review
REVIEW_OUTCOMES: dict[str, tuple[str | None, str]] = {
    "release": (None, "review_release"),
    "release_minor_edits": ("changes_requested", "review_minor_edits"),
    "do_not_release": ("under_discussion", "review_discuss"),
}
REVISE = "review_revise"
# Timestamps are not content, and to_jsonb writes them in the session's time zone
_UNREVIEWED_FIELDS = gda_service.BOOKKEEPING_FIELDS | {
    c.name for c in GDA.__table__.columns if isinstance(c.type, DateTime)
}

_gene_scores = table("gene_scores", column("gene_id"), column("percentage_score"))


def _display_name(user: User | None) -> str:
    if user is None:
        return "Unknown"
    return user.full_name or user.username


def _can_review(user: User) -> bool:
    return bool(user.is_active) and user.role in REVIEWER_ROLES


# AI-approved records in the pool: awaiting an expert and not in any reviewer's hands
_POOLED = (
    GDA.status == "published",
    GDA.approval_kind == "ai",
    GDA.human_reviewed_at.is_(None),
    GDA.review_state.is_(None),
)


def _serialize_assignments(db: Session) -> None:
    """One assignment change at a time until commit: two pulls must not pick the same genes,
    share a batch number or give one reviewer two open batches."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('review_assignments'))"))


def _lock_gene_records(db: Session, gene_id: int) -> list[GDA]:
    """Lock a gene's records in id order. Always records first, then the assignment."""
    return (
        db.query(GDA)
        .filter(GDA.gene_id == gene_id)
        .order_by(GDA.id)
        .populate_existing()
        .with_for_update()
        .all()
    )


def _next_batch_number(db: Session, reviewer_id: int) -> int:
    last = (
        db.query(func.max(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer_id)
        .scalar()
    )
    return (last or 0) + 1


def _commit_batch(
    db: Session, assignments: list[ReviewAssignment], records: list[GDA], actor: User
) -> None:
    """Store the assignments and move their (locked) records into review together."""
    try:
        db.add_all(assignments)
        db.flush()
        for rec in records:
            rec.review_state = "in_review"
            gda_service._log(db, rec, "review_assign", actor)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "uq_review_assignments_active_gene" not in str(exc):
            raise
        raise ResourceConflictError(
            "Batch", "one or more genes were assigned concurrently; please try again"
        ) from exc


def _withdraw(
    db: Session, assignment: ReviewAssignment, actor: User | None, reason: str | None = None
) -> int | None:
    """Close an open assignment and return its undecided records to the pool.

    Returns the number of records, or None if the assignment was closed meanwhile.
    """
    records = _lock_gene_records(db, assignment.gene_id)
    db.refresh(assignment, with_for_update=True)
    if assignment.state != "assigned":
        return None
    assignment.state = "withdrawn"
    assignment.completed_at = datetime.now(UTC)
    db.flush()
    returned = [r for r in records if r.status == "published" and r.review_state == "in_review"]
    for rec in returned:
        rec.review_state = None
        gda_service._log(db, rec, "review_withdraw", actor, reason)
    return len(returned)


def free_ineligible_assignments(db: Session) -> int:
    """Return genes held by deactivated users, or users without a reviewing role, to the pool.

    Runs before every pull and assignment; call it after deactivating a user or changing their
    role to free the genes at once. Logged as a system action with the reason, not under whoever
    pulls next. Does not commit.
    """
    _serialize_assignments(db)
    stranded = (
        db.query(ReviewAssignment, User)
        .join(User, User.id == ReviewAssignment.reviewer_id)
        .filter(
            ReviewAssignment.state == "assigned",
            or_(User.is_active.is_not(True), User.role.not_in(REVIEWER_ROLES)),
        )
        .order_by(ReviewAssignment.gene_id)
        .all()
    )
    freed = 0
    for assignment, user in stranded:
        why = f"has the role '{user.role}'" if user.is_active else "is deactivated"
        reason = f"reviewer {user.id} {why}"
        freed += _withdraw(db, assignment, None, reason) is not None
    return freed


def _select_batch_genes(
    db: Session,
    *,
    clinical_group: str,
    reviewer_id: int,
    limit: int = BATCH_SIZE,
) -> list[tuple[int, str]]:
    """Select up to `limit` unassigned AI-pending genes in `clinical_group`, highest score first,
    leaving out genes the reviewer declined or whose curation they authored."""
    active_gene_ids = db.query(ReviewAssignment.gene_id).filter(
        ReviewAssignment.state == "assigned"
    )
    declined_ids = db.query(ReviewAssignment.gene_id).filter(
        ReviewAssignment.reviewer_id == reviewer_id,
        ReviewAssignment.state == "declined",
    )
    # Author means curator_id, the KGDB author. Gene Curator names its curator as text only
    # (external_curator), so a reviewer who curated the gene there is not recognised
    authored_ids = db.query(GDA.gene_id).filter(*_POOLED, GDA.curator_id == reviewer_id)
    query = (
        db.query(Gene.id, Gene.approved_symbol)
        .join(GDA, GDA.gene_id == Gene.id)
        .outerjoin(_gene_scores, _gene_scores.c.gene_id == Gene.id)
        .filter(
            *_POOLED,
            GDA.clinical_group["primary"].astext == clinical_group,
            ~Gene.id.in_(active_gene_ids),
            ~Gene.id.in_(declined_ids),
            ~Gene.id.in_(authored_ids),
        )
    )

    score_expr = func.coalesce(_gene_scores.c.percentage_score, 0)
    rows = (
        query.group_by(Gene.id, Gene.approved_symbol, _gene_scores.c.percentage_score)
        .order_by(score_expr.desc(), Gene.approved_symbol.asc())
        .limit(limit)
        .all()
    )
    return [(gid, sym) for gid, sym in rows]


def _assign_batch(
    db: Session,
    *,
    reviewer: User,
    clinical_group: str,
    actor: User,
) -> BatchAssignResponse:
    """Assign up to BATCH_SIZE highest-scoring genes of `clinical_group` to `reviewer`."""
    genes = _select_batch_genes(db, clinical_group=clinical_group, reviewer_id=reviewer.id)
    # Lock all pending AI associations of the selected genes; a gene whose last one was decided
    # since the selection (e.g. marked human-reviewed by a curator) drops out
    pending_records = (
        db.query(GDA)
        .filter(GDA.gene_id.in_([gid for gid, _ in genes]), *_POOLED)
        .order_by(GDA.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    pending_ids = {rec.gene_id for rec in pending_records}
    genes = [(gid, sym) for gid, sym in genes if gid in pending_ids]
    if not genes:
        raise ResourceConflictError(
            "Batch", f"no unassigned genes remain in clinical group '{clinical_group}'"
        )

    batch_number = _next_batch_number(db, reviewer.id)
    now = datetime.now(UTC)
    due_at = now + timedelta(days=BATCH_DUE_DAYS)
    assignments = [
        ReviewAssignment(
            batch_number=batch_number,
            clinical_group=clinical_group,
            reviewer_id=reviewer.id,
            gene_id=gid,
            state="assigned",
            assigned_at=now,
            due_at=due_at,
        )
        for gid, _ in genes
    ]
    _commit_batch(db, assignments, pending_records, actor)

    return BatchAssignResponse(
        batch_number=batch_number,
        clinical_group=clinical_group,
        reviewer_id=reviewer.id,
        reviewer_name=_display_name(reviewer),
        assigned_count=len(genes),
        gene_symbols=[sym for _, sym in genes],
        due_at=due_at,
    )


def pull_next_batch(
    db: Session,
    reviewer: User,
    clinical_group: str | None = None,
) -> BatchAssignResponse:
    """Reviewer pulls their next 10-gene batch only after their current batch is done."""
    free_ineligible_assignments(db)
    if get_open_count(db, reviewer) > 0:
        raise ResourceConflictError(
            "Batch", "finish your current open batch before pulling the next one"
        )

    groups = list(reviewer.clinical_groups or [])
    if clinical_group is not None:
        if clinical_group not in CLINICAL_GROUPS:
            raise DomainValidationError("clinical_group", f"unknown group '{clinical_group}'")
        if clinical_group not in groups and reviewer.role != "admin":
            raise PermissionDeniedError(
                f"a reviewer assigned to '{clinical_group}'", "pulling a batch from this group"
            )
        candidates = [clinical_group]
    else:
        candidates = groups

    if not candidates:
        raise ResourceConflictError(
            "Batch", "no clinical group is assigned to your reviewer profile yet"
        )

    for group in candidates:
        if _select_batch_genes(db, clinical_group=group, reviewer_id=reviewer.id, limit=1):
            return _assign_batch(db, reviewer=reviewer, clinical_group=group, actor=reviewer)

    raise ResourceConflictError("Batch", "no unassigned genes remain in your clinical group(s)")


def admin_assign_next_batch(
    db: Session,
    clinical_group: str,
    admin: User,
) -> BatchAssignResponse:
    """Admin assigns the next 10-gene batch to the group reviewer with the fewest open genes."""
    if clinical_group not in CLINICAL_GROUPS:
        raise DomainValidationError("clinical_group", f"unknown group '{clinical_group}'")
    free_ineligible_assignments(db)

    eligible = (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            User.role.in_(REVIEWER_ROLES),
            User.clinical_groups.contains([clinical_group]),
        )
        .order_by(User.id.asc())
        .all()
    )
    if not eligible:
        raise ResourceConflictError(
            "Batch", f"no active reviewers are configured for clinical group '{clinical_group}'"
        )

    user_ids = [u.id for u in eligible]
    open_by_user = dict(
        db.query(ReviewAssignment.reviewer_id, func.count(ReviewAssignment.id))
        .filter(
            ReviewAssignment.reviewer_id.in_(user_ids),
            ReviewAssignment.state == "assigned",
        )
        .group_by(ReviewAssignment.reviewer_id)
        .all()
    )
    total_by_user = dict(
        db.query(ReviewAssignment.reviewer_id, func.count(ReviewAssignment.id))
        .filter(ReviewAssignment.reviewer_id.in_(user_ids))
        .group_by(ReviewAssignment.reviewer_id)
        .all()
    )
    ranked = sorted(
        eligible,
        key=lambda u: (open_by_user.get(u.id, 0), total_by_user.get(u.id, 0), u.id),
    )

    for candidate in ranked:
        if _select_batch_genes(
            db, clinical_group=clinical_group, reviewer_id=candidate.id, limit=1
        ):
            return _assign_batch(db, reviewer=candidate, clinical_group=clinical_group, actor=admin)

    raise ResourceConflictError(
        "Batch", f"no unassigned genes remain in clinical group '{clinical_group}'"
    )


def admin_assign_genes(
    db: Session,
    payload: AssignGenesRequest,
    admin: User,
) -> BatchAssignResponse:
    """Admin assigns an explicit list of unassigned AI-pending genes to a specific reviewer."""
    reviewer = db.query(User).filter(User.id == payload.reviewer_id).first()
    if reviewer is None:
        raise HTTPException(status_code=404, detail=f"User {payload.reviewer_id} not found")
    if not _can_review(reviewer):
        raise DomainValidationError(
            "reviewer_id", "target user must be an active reviewer, curator, or admin"
        )
    free_ineligible_assignments(db)

    requested_upper = payload.gene_symbols
    gene_rows = db.query(Gene).filter(func.upper(Gene.approved_symbol).in_(requested_upper)).all()
    by_upper = {g.approved_symbol.upper(): g for g in gene_rows}
    missing = [sym for sym in requested_upper if sym not in by_upper]
    if missing:
        raise DomainValidationError("gene_symbols", f"unknown gene symbol(s): {', '.join(missing)}")

    ordered_genes = [by_upper[sym] for sym in requested_upper]
    gene_ids = [g.id for g in ordered_genes]

    active_ids = {
        gid
        for (gid,) in db.query(ReviewAssignment.gene_id)
        .filter(
            ReviewAssignment.gene_id.in_(gene_ids),
            ReviewAssignment.state == "assigned",
        )
        .all()
    }
    if active_ids:
        taken = [g.approved_symbol for g in ordered_genes if g.id in active_ids]
        raise ResourceConflictError("Batch", f"gene(s) already assigned: {', '.join(taken)}")

    pending_records = (
        db.query(GDA)
        .filter(
            GDA.gene_id.in_(gene_ids),
            *_POOLED,
        )
        .order_by(GDA.id.asc())
        .populate_existing()
        .with_for_update()
        .all()
    )
    pending_by_gene: dict[int, list[GDA]] = defaultdict(list)
    for rec in pending_records:
        pending_by_gene[rec.gene_id].append(rec)

    not_pending = [g.approved_symbol for g in ordered_genes if not pending_by_gene.get(g.id)]
    if not_pending:
        raise ResourceConflictError(
            "Batch",
            "gene(s) have no unassigned AI-curated associations awaiting review: "
            + ", ".join(not_pending),
        )
    authored = [  # by curator_id only, see _select_batch_genes
        g.approved_symbol
        for g in ordered_genes
        if any(r.curator_id == reviewer.id for r in pending_by_gene[g.id])
    ]
    if authored:
        raise DomainValidationError(
            "reviewer_id", f"the reviewer authored the curation of: {', '.join(authored)}"
        )

    group_by_gene: dict[int, str] = {}
    missing_group: list[str] = []
    for g in ordered_genes:
        if payload.clinical_group is not None:
            group_by_gene[g.id] = payload.clinical_group
            continue
        derived = next(
            (
                (r.clinical_group or {}).get("primary")
                for r in pending_by_gene[g.id]
                if (r.clinical_group or {}).get("primary") in CLINICAL_GROUPS
            ),
            None,
        )
        if derived is None:
            missing_group.append(g.approved_symbol)
        else:
            group_by_gene[g.id] = derived

    if missing_group:
        raise DomainValidationError(
            "clinical_group",
            "gene(s) lack a valid primary clinical_group and no clinical_group override was given: "
            + ", ".join(missing_group),
        )

    batch_number = _next_batch_number(db, reviewer.id)
    now = datetime.now(UTC)
    due_at = now + timedelta(days=payload.due_days)
    assignments = [
        ReviewAssignment(
            batch_number=batch_number,
            clinical_group=group_by_gene[g.id],
            reviewer_id=reviewer.id,
            gene_id=g.id,
            state="assigned",
            assigned_at=now,
            due_at=due_at,
        )
        for g in ordered_genes
    ]
    _commit_batch(db, assignments, pending_records, admin)

    unique_groups = {group_by_gene[g.id] for g in ordered_genes}
    batch_group = (
        payload.clinical_group
        if payload.clinical_group is not None
        else (next(iter(unique_groups)) if len(unique_groups) == 1 else "mixed")
    )
    return BatchAssignResponse(
        batch_number=batch_number,
        clinical_group=batch_group,
        reviewer_id=reviewer.id,
        reviewer_name=_display_name(reviewer),
        assigned_count=len(ordered_genes),
        gene_symbols=[g.approved_symbol for g in ordered_genes],
        due_at=due_at,
    )


def list_open_assignments(db: Session) -> list[OpenAssignmentItem]:
    """Every open assignment, the longest-due first, so an admin can release or reassign one."""
    now = datetime.now(UTC)
    rows = (
        db.query(ReviewAssignment)
        .options(
            joinedload(ReviewAssignment.gene).load_only(Gene.approved_symbol),
            joinedload(ReviewAssignment.reviewer),
        )
        .filter(ReviewAssignment.state == "assigned")
        .order_by(ReviewAssignment.due_at, ReviewAssignment.id)
        .all()
    )
    return [
        OpenAssignmentItem(
            assignment_id=a.id,
            gene_symbol=a.gene.approved_symbol,
            reviewer_id=a.reviewer_id,
            reviewer_name=_display_name(a.reviewer),
            reviewer_eligible=_can_review(a.reviewer),
            batch_number=a.batch_number,
            clinical_group=a.clinical_group,
            assigned_at=a.assigned_at,
            due_at=a.due_at,
            overdue=a.due_at < now,
        )
        for a in rows
    ]


def admin_release_assignment(
    db: Session, assignment_id: int, payload: ReleaseAssignmentRequest, admin: User
) -> ReleaseAssignmentResponse:
    """Admin takes a gene back from its reviewer: to the pool, or straight to another reviewer."""
    _serialize_assignments(db)
    assignment = db.query(ReviewAssignment).filter(ReviewAssignment.id == assignment_id).first()
    if assignment is None:
        raise HTTPException(status_code=404, detail=f"Assignment {assignment_id} not found")
    if payload.reassign_to == assignment.reviewer_id:
        raise DomainValidationError("reassign_to", "the gene is already assigned to this reviewer")
    returned = _withdraw(db, assignment, admin)
    if returned is None:
        raise ResourceConflictError("Assignment", f"assignment is already {assignment.state}")
    symbol = assignment.gene.approved_symbol
    response = ReleaseAssignmentResponse(
        assignment_id=assignment.id,
        gene_symbol=symbol,
        previous_reviewer_id=assignment.reviewer_id,
        previous_reviewer_name=_display_name(assignment.reviewer),
        released_associations=returned,
    )
    if payload.reassign_to is None:
        db.commit()
    else:  # commits both changes together, or neither
        response.new_batch = admin_assign_genes(
            db,
            AssignGenesRequest(
                reviewer_id=payload.reassign_to,
                gene_symbols=[symbol],
                clinical_group=assignment.clinical_group,
                due_days=payload.due_days,
            ),
            admin,
        )
    # A gene that got stuck before 0038 has no record under review to carry an event
    logger.sync_info(
        "Review assignment released by admin",
        assignment_id=assignment_id,
        gene_symbol=symbol,
        admin=admin.username,
        reassigned_to=payload.reassign_to,
    )
    return response


def _revision_blocked(db: Session, record: GDA, review: GdaReview) -> str | None:
    """Why `review`, its reviewer's latest one of `record`, can no longer be changed.

    None if it can: it still is the latest decision, on the content the record has now.
    """
    if record.status != "published" or record.approval_kind != "ai":
        return "the record is no longer a published AI-approved record"
    other_assignment = exists().where(
        ReviewAssignment.gene_id == record.gene_id,
        ReviewAssignment.state == "assigned",
        ReviewAssignment.reviewer_id != review.reviewer_id,
    )
    newer_review = exists().where(GdaReview.association_id == record.id, GdaReview.id > review.id)
    if db.query(or_(other_assignment, newer_review)).scalar():
        return "another reviewer has reviewed this gene since or is reviewing it now"

    # A review and its event share a transaction, and so now()
    decided = (
        db.query(Event)
        .filter(
            Event.association_id == record.id,
            Event.user_id == review.reviewer_id,
            Event.at == review.created_at,
            Event.action.in_((REVIEW_OUTCOMES[review.decision][1], REVISE)),
        )
        .order_by(Event.id.desc())
        .first()
    )
    if decided is None or review.assignment is None:
        return "it cannot be verified that the content is still the one you reviewed"
    later = {
        action
        for (action,) in db.query(Event.action).filter(
            Event.association_id == record.id, Event.id > decided.id, Event.action != METADATA
        )
    }
    if later & {"human_review", "publish"}:
        return "a curator has confirmed this record since your review"
    current = db.execute(
        text("SELECT to_jsonb(g) FROM gene_disease_associations g WHERE id = :id"),
        {"id": record.id},
    ).scalar_one()
    if later or any(
        gda_service._content(value) != gda_service._content(decided.snapshot.get(field))
        for field, value in current.items()
        if field not in _UNREVIEWED_FIELDS
    ):
        return "the reviewed content has changed since your review"
    return None


def submit_review(
    db: Session,
    association_id: int,
    payload: SubmitReviewRequest,
    reviewer: User,
) -> SubmittedReviewResponse:
    """Validate and record an expert review decision with stale-edit protection and event log.

    On a record the reviewer already decided this revises their review: a new row and event, the
    earlier ones stay, and the assignment is left as it is.
    """
    gene_id = db.query(GDA.gene_id).filter(GDA.id == association_id).scalar()
    gene_records = _lock_gene_records(db, gene_id) if gene_id is not None else []
    record = gda_service._locked(db, association_id)
    gda_service._require_status(record, "published")
    prior = None
    if record.human_reviewed_at is not None or record.review_state != "in_review":
        prior = (
            db.query(GdaReview)
            .filter(GdaReview.association_id == record.id, GdaReview.reviewer_id == reviewer.id)
            .order_by(GdaReview.id.desc())
            .first()
        )
        if prior and prior.decision == "outside_expertise":  # gave the record back: no decision
            prior = None
    if record.approval_kind != "ai" or (prior is None and record.review_state != "in_review"):
        raise ResourceConflictError(
            "Association", "association is not an AI-approved record awaiting expert review"
        )
    if reviewer.username == gda_service.IMPORT_USERNAME:
        raise PermissionDeniedError("a domain expert reviewer", "submitting a review")
    gda_service._require_reviewer(record, reviewer)

    if prior is not None:
        blocked = _revision_blocked(db, record, prior)
        if blocked:
            raise ResourceConflictError(
                "Association", f"your review can no longer be changed: {blocked}"
            )
        if payload.decision == "outside_expertise":
            raise DomainValidationError(
                "decision", "a submitted review cannot be changed to 'outside my expertise'"
            )
        assignment = prior.assignment
    else:
        assignment = (
            db.query(ReviewAssignment)
            .filter(
                ReviewAssignment.gene_id == record.gene_id,
                ReviewAssignment.reviewer_id == reviewer.id,
                ReviewAssignment.state == "assigned",
            )
            .with_for_update()
            .first()
        )
    if assignment is None:
        raise PermissionDeniedError("the assigned reviewer for this gene", "reviewing this record")

    gda_service._require_seen(
        record, ReviewDecision(expected_updated_at=payload.expected_updated_at)
    )

    cleaned_comment = payload.comment.strip() if payload.comment else None
    if payload.decision == "release":
        if payload.score is None or payload.score < 7:
            raise DomainValidationError(
                "score", "releasing a record requires an agreement score of 7 or more"
            )
    else:
        if not cleaned_comment:
            raise DomainValidationError(
                "comment", "a comment is required for any decision other than Release"
            )
        if payload.decision in ("release_minor_edits", "do_not_release") and payload.score is None:
            raise DomainValidationError("score", "an agreement score from 0 to 10 is required")

    now = datetime.now(UTC)
    review = GdaReview(
        association_id=record.id,
        assignment_id=assignment.id,
        reviewer_id=reviewer.id,
        reviewed_version_at=record.updated_at,
        reviewed_external_id=record.external_id,
        checks=payload.checks.model_dump(),
        score=payload.score,
        decision=payload.decision,
        comment=cleaned_comment,
        time_spent_seconds=payload.time_spent_seconds,
    )
    db.add(review)

    if payload.decision in REVIEW_OUTCOMES:
        released = payload.decision == "release"
        record.human_reviewed_at = now if released else None
        record.human_reviewer_id = reviewer.id if released else None
        record.review_state, action = REVIEW_OUTCOMES[payload.decision]
        gda_service._log(db, record, REVISE if prior else action, reviewer)
    else:  # outside_expertise: return still-in-review associations of this gene to the pool
        assignment.state = "declined"
        assignment.completed_at = now
        for sibling in gene_records:
            if sibling.status == "published" and sibling.review_state == "in_review":
                sibling.review_state = None
                gda_service._log(db, sibling, "review_decline", reviewer)

    db.commit()  # _log completed the assignment if this was the gene's last open record
    db.refresh(review)
    db.refresh(record)
    db.refresh(assignment)

    return SubmittedReviewResponse(
        id=review.id,
        association_id=review.association_id,
        assignment_id=review.assignment_id,
        score=review.score,
        decision=review.decision,
        comment=review.comment,
        checks=ReviewChecks(**review.checks),
        time_spent_seconds=review.time_spent_seconds,
        created_at=review.created_at,
        association_updated_at=record.updated_at,
        review_state=record.review_state,
        human_reviewed_at=record.human_reviewed_at,
        assignment_state=assignment.state,
    )


def get_open_count(db: Session, reviewer: User) -> int:
    return (
        db.query(func.count(ReviewAssignment.id))
        .filter(ReviewAssignment.reviewer_id == reviewer.id, ReviewAssignment.state == "assigned")
        .scalar()
        or 0
    )


def _reviewed_in(reviewer: User) -> Any:
    """The reviewer decided on a record of this gene under this assignment."""
    return exists().where(
        GdaReview.assignment_id == ReviewAssignment.id,
        GdaReview.reviewer_id == reviewer.id,
        GdaReview.decision != "outside_expertise",
    )


def _queue_rows(
    db: Session, reviewer: User, assignments: list[ReviewAssignment]
) -> list[QueueGeneRow]:
    gene_ids = [a.gene_id for a in assignments]
    records = (
        db.query(GDA)
        .options(selectinload(GDA.human_reviewer))
        .filter(GDA.gene_id.in_(gene_ids), GDA.status == "published")
        .order_by(GDA.id.asc())
        .all()
    )
    records_by_gene: dict[int, list[GDA]] = defaultdict(list)
    for rec in records:
        records_by_gene[rec.gene_id].append(rec)

    assoc_ids = [r.id for r in records]
    latest_reviews: dict[int, GdaReview] = {}
    if assoc_ids:
        rev_rows = (
            db.query(GDA.id, GdaReview)
            .join(GdaReview, GdaReview.association_id == GDA.id)
            .filter(
                GdaReview.association_id.in_(assoc_ids),
                GdaReview.reviewer_id == reviewer.id,
            )
            .order_by(GdaReview.created_at.asc(), GdaReview.id.asc())
            .all()
        )
        for aid, rev in rev_rows:
            latest_reviews[aid] = rev

    rows: list[QueueGeneRow] = []
    for asgn in assignments:
        items: list[QueueAssociationItem] = []
        for rec in records_by_gene.get(asgn.gene_id, []):
            my_rev = latest_reviews.get(rec.id)
            hr = rec.human_reviewer
            hr_name = _display_name(hr) if hr and hr.display_consent else None
            items.append(
                QueueAssociationItem(
                    association_id=rec.id,
                    disease_id=rec.disease_id,
                    disease_name=rec.disease_name,
                    relationship_type=rec.relationship_type,
                    risk_allele=rec.risk_allele,
                    evidence_strength=rec.evidence_strength,
                    approval_kind=rec.approval_kind,
                    approval_model=rec.approval_model,
                    human_reviewed_at=rec.human_reviewed_at,
                    human_reviewer_name=hr_name,
                    review_state=rec.review_state,
                    your_score=my_rev.score if my_rev else None,
                    your_decision=my_rev.decision if my_rev else None,
                )
            )
        rows.append(
            QueueGeneRow(
                assignment_id=asgn.id,
                gene_id=asgn.gene_id,
                gene_symbol=asgn.gene.approved_symbol,
                state=asgn.state,
                assigned_at=asgn.assigned_at,
                due_at=asgn.due_at,
                completed_at=asgn.completed_at,
                associations=items,
            )
        )
    return rows


def get_my_queue(db: Session, reviewer: User) -> MyQueueResponse:
    """Return the reviewer's current open batch (or latest batch if all done), and the genes
    they reviewed in other batches."""
    open_batch_num = (
        db.query(func.min(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer.id, ReviewAssignment.state == "assigned")
        .scalar()
    )
    batch_num = open_batch_num or (
        db.query(func.max(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer.id, ReviewAssignment.state != "withdrawn")
        .scalar()
    )
    groups = list(reviewer.clinical_groups or [])
    mine = (
        db.query(ReviewAssignment)
        .options(selectinload(ReviewAssignment.gene))
        .filter(ReviewAssignment.reviewer_id == reviewer.id)
    )
    assignments = (
        mine.filter(
            ReviewAssignment.batch_number == batch_num,
            ReviewAssignment.state != "withdrawn",
        )
        .order_by(ReviewAssignment.id.asc())
        .all()
    )
    earlier: dict[int, ReviewAssignment] = {}  # by gene: one assigned twice is listed once
    for asgn in (
        mine.filter(
            _reviewed_in(reviewer),
            ReviewAssignment.gene_id.not_in([a.gene_id for a in assignments]),
        )
        .order_by(ReviewAssignment.id.desc())
        .all()
    ):
        earlier.setdefault(asgn.gene_id, asgn)

    open_genes = sum(1 for a in assignments if a.state == "assigned")
    done_genes = len(assignments) - open_genes
    return MyQueueResponse(
        batch_number=batch_num,
        clinical_group=assignments[0].clinical_group if assignments else None,
        total_genes=len(assignments),
        done_genes=done_genes,
        open_genes=open_genes,
        can_pull_next=(open_genes == 0 and bool(groups)),
        available_groups=groups,
        rows=_queue_rows(db, reviewer, assignments),
        earlier_rows=_queue_rows(db, reviewer, list(earlier.values())),
    )


def get_gene_context(db: Session, symbol: str, reviewer: User) -> GeneReviewContextResponse:
    """Return this reviewer's assignment and prior reviews for `symbol` (never another reviewer's)."""
    gene = db.query(Gene).filter(func.upper(Gene.approved_symbol) == symbol.upper()).first()
    if gene is None:
        return GeneReviewContextResponse(assigned=False)

    assignment = (
        db.query(ReviewAssignment)
        .filter(
            ReviewAssignment.gene_id == gene.id,
            ReviewAssignment.reviewer_id == reviewer.id,
            # A gene taken back after a partial review: the submitted review is still theirs
            or_(ReviewAssignment.state != "withdrawn", _reviewed_in(reviewer)),
        )
        .order_by(
            (ReviewAssignment.state == "assigned").desc(),
            ReviewAssignment.id.desc(),
        )
        .first()
    )
    if assignment is None:
        return GeneReviewContextResponse(assigned=False)

    batch_rows = (
        db.query(ReviewAssignment.id, ReviewAssignment.state, Gene.approved_symbol)
        .join(Gene, Gene.id == ReviewAssignment.gene_id)
        .filter(
            ReviewAssignment.reviewer_id == reviewer.id,
            ReviewAssignment.batch_number == assignment.batch_number,
            ReviewAssignment.state != "withdrawn",
        )
        .order_by(ReviewAssignment.id.asc())
        .all()
    )
    batch_ids = [row[0] for row in batch_rows]
    in_batch = assignment.id in batch_ids  # not once it was taken back
    batch_position = batch_ids.index(assignment.id) + 1 if in_batch else None
    next_gene_symbol = next(
        (sym for aid, state, sym in batch_rows if state == "assigned" and aid > assignment.id),
        next(
            (sym for aid, state, sym in batch_rows if state == "assigned" and aid < assignment.id),
            None,
        ),
    )

    rev_rows = (
        db.query(GdaReview)
        .join(GDA, GDA.id == GdaReview.association_id)
        .filter(GDA.gene_id == gene.id, GdaReview.reviewer_id == reviewer.id)
        .order_by(GdaReview.created_at.asc(), GdaReview.id.asc())
        .all()
    )
    latest = {r.association_id: r for r in rev_rows}
    by_assoc = {
        r.association_id: ExistingReviewSummary(
            id=r.id,
            association_id=r.association_id,
            checks=ReviewChecks(**r.checks),
            score=r.score,
            decision=r.decision,
            comment=r.comment,
            created_at=r.created_at,
            revision_blocked=(
                "you returned this gene to the pool"
                if r.decision == "outside_expertise"
                else _revision_blocked(db, r.association, r)
            ),
        )
        for r in latest.values()
    }

    return GeneReviewContextResponse(
        assigned=(assignment.state == "assigned"),
        assignment_id=assignment.id,
        batch_number=assignment.batch_number,
        batch_position=batch_position,
        batch_total=len(batch_ids) if in_batch else None,
        clinical_group=assignment.clinical_group,
        assignment_state=assignment.state,
        next_gene_symbol=next_gene_symbol,
        reviews_by_association=by_assoc,
    )


def get_admin_overview(db: Session) -> AdminReviewOverviewResponse:
    """Admin dashboard metrics: counts, needs-attention records, and per-group progress."""
    # Only the columns counted or shown: evidence_data alone is tens of KB per record
    ai_published = (
        db.query(
            GDA.id,
            GDA.gene_id,
            Gene.approved_symbol,
            GDA.disease_id,
            GDA.disease_name,
            GDA.external_url,
            GDA.approval_kind,
            GDA.approval_model,
            GDA.human_reviewed_at,
            GDA.review_state,
            GDA.clinical_group["primary"].astext.label("group"),
        )
        .join(Gene, Gene.id == GDA.gene_id)
        .filter(GDA.status == "published", GDA.approval_kind == "ai")
        .all()
    )
    total_ai_associations = len(ai_published)
    total_ai_genes = len({r.gene_id for r in ai_published})
    human_reviewed = sum(1 for r in ai_published if r.human_reviewed_at is not None)
    under_discussion = sum(1 for r in ai_published if r.review_state == "under_discussion")

    # Genes of deactivated or former reviewers are freed by the next pull: count them as unassigned
    open_assignments = (
        db.query(ReviewAssignment)
        .join(User, User.id == ReviewAssignment.reviewer_id)
        .filter(
            ReviewAssignment.state == "assigned",
            User.is_active.is_(True),
            User.role.in_(REVIEWER_ROLES),
        )
        .all()
    )
    open_batches = len({(a.reviewer_id, a.batch_number) for a in open_assignments})
    open_genes = len(open_assignments)

    # Needs attention: records in under_discussion or changes_requested with latest review info
    attention_records = [
        r for r in ai_published if r.review_state in ("under_discussion", "changes_requested")
    ]
    latest_by_assoc: dict[int, GdaReview] = {}
    if attention_records:
        att_ids = [r.id for r in attention_records]
        for rev in (
            db.query(GdaReview)
            .options(selectinload(GdaReview.reviewer))
            .filter(GdaReview.association_id.in_(att_ids))
            .order_by(GdaReview.created_at.asc(), GdaReview.id.asc())
            .all()
        ):
            latest_by_assoc[rev.association_id] = rev

    needs_attention = [
        NeedsAttentionItem(
            association_id=r.id,
            gene_symbol=r.approved_symbol,
            disease_id=r.disease_id,
            disease_name=r.disease_name,
            external_url=r.external_url,
            approval_kind=r.approval_kind,
            approval_model=r.approval_model,
            human_reviewed_at=r.human_reviewed_at,
            human_reviewer_name=None,
            review_state=r.review_state,
            score=latest_by_assoc[r.id].score if r.id in latest_by_assoc else None,
            reviewer_name=(
                _display_name(latest_by_assoc[r.id].reviewer) if r.id in latest_by_assoc else None
            ),
            comment=latest_by_assoc[r.id].comment if r.id in latest_by_assoc else None,
            reviewed_at=latest_by_assoc[r.id].created_at if r.id in latest_by_assoc else None,
        )
        for r in sorted(
            attention_records,
            key=lambda x: (x.review_state != "under_discussion", x.approved_symbol),
        )
    ]

    # Per-group summary
    active_reviewers = (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            User.role.in_(REVIEWER_ROLES),
            User.clinical_groups.isnot(None),
        )
        .order_by(User.full_name.asc(), User.username.asc())
        .all()
    )
    active_gene_ids = {a.gene_id for a in open_assignments}
    batches_by_group: dict[str, set[tuple[int, int]]] = defaultdict(set)
    for a in open_assignments:
        batches_by_group[a.clinical_group].add((a.reviewer_id, a.batch_number))

    groups_out: list[AdminGroupRow] = []
    for group_key in CLINICAL_GROUPS:
        g_records = [r for r in ai_published if r.group == group_key]
        g_genes = {r.gene_id for r in g_records}
        g_released = sum(1 for r in g_records if r.human_reviewed_at is not None)
        g_unassigned_genes = {
            r.gene_id
            for r in g_records
            if r.human_reviewed_at is None
            and r.review_state in (None, "in_review")
            and r.gene_id not in active_gene_ids
        }
        g_reviewers = [
            _display_name(u) for u in active_reviewers if group_key in (u.clinical_groups or [])
        ]
        groups_out.append(
            AdminGroupRow(
                clinical_group=group_key,
                reviewers=g_reviewers,
                records=len(g_records),
                genes=len(g_genes),
                released=g_released,
                open_batches=len(batches_by_group[group_key]),
                unassigned_genes=len(g_unassigned_genes),
            )
        )

    return AdminReviewOverviewResponse(
        stats=AdminReviewStats(
            total_ai_associations=total_ai_associations,
            total_ai_genes=total_ai_genes,
            human_reviewed=human_reviewed,
            under_discussion=under_discussion,
            open_batches=open_batches,
            open_genes=open_genes,
        ),
        needs_attention=needs_attention,
        groups=groups_out,
    )
