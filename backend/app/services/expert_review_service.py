"""Expert review workflow: batch assignment, review submission, queue, and admin overview."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import column, func, table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.core.exceptions import GeneNotFoundError, PermissionDeniedError, ResourceConflictError
from app.core.exceptions import ValidationError as DomainValidationError
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene import Gene
from app.models.gene_disease_association import CLINICAL_GROUPS
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.user import User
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
    QueueAssociationItem,
    QueueGeneRow,
    ReviewChecks,
    SubmitReviewRequest,
    SubmittedReviewResponse,
)
from app.schemas.gene_disease_association import ReviewDecision
from app.services import gene_disease_association_service as gda_service

BATCH_SIZE = 10
BATCH_DUE_DAYS = 21

_gene_scores = table("gene_scores", column("gene_id"), column("percentage_score"))


def _display_name(user: User | None) -> str:
    if user is None:
        return "Unknown"
    return user.full_name or user.username


def _select_batch_genes(
    db: Session,
    *,
    clinical_group: str,
    exclude_reviewer_id: int | None = None,
    limit: int = BATCH_SIZE,
) -> list[tuple[int, str]]:
    """Select up to `limit` unassigned AI-pending genes in `clinical_group`, highest score first."""
    active_gene_ids = db.query(ReviewAssignment.gene_id).filter(
        ReviewAssignment.state == "assigned"
    )
    query = (
        db.query(Gene.id, Gene.approved_symbol)
        .join(GDA, GDA.gene_id == Gene.id)
        .outerjoin(_gene_scores, _gene_scores.c.gene_id == Gene.id)
        .filter(
            GDA.status == "published",
            GDA.approval_kind == "ai",
            GDA.human_reviewed_at.is_(None),
            GDA.review_state.is_(None),
            GDA.clinical_group["primary"].astext == clinical_group,
            ~Gene.id.in_(active_gene_ids),
        )
    )
    if exclude_reviewer_id is not None:
        declined_ids = db.query(ReviewAssignment.gene_id).filter(
            ReviewAssignment.reviewer_id == exclude_reviewer_id,
            ReviewAssignment.state == "declined",
        )
        query = query.filter(~Gene.id.in_(declined_ids))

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
    genes = _select_batch_genes(
        db, clinical_group=clinical_group, exclude_reviewer_id=reviewer.id, limit=BATCH_SIZE
    )
    if not genes:
        raise ResourceConflictError(
            "Batch", f"no unassigned genes remain in clinical group '{clinical_group}'"
        )

    last_batch = (
        db.query(func.max(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer.id)
        .scalar()
        or 0
    )
    batch_number = last_batch + 1
    now = datetime.now(UTC)
    due_at = now + timedelta(days=BATCH_DUE_DAYS)
    gene_ids = [gid for gid, _ in genes]

    for gid, _ in genes:
        db.add(
            ReviewAssignment(
                batch_number=batch_number,
                clinical_group=clinical_group,
                reviewer_id=reviewer.id,
                gene_id=gid,
                state="assigned",
                assigned_at=now,
                due_at=due_at,
            )
        )

    # Lock and move all pending AI associations of the selected genes into 'in_review' together.
    pending_records = (
        db.query(GDA)
        .filter(
            GDA.gene_id.in_(gene_ids),
            GDA.status == "published",
            GDA.approval_kind == "ai",
            GDA.human_reviewed_at.is_(None),
            GDA.review_state.is_(None),
        )
        .with_for_update()
        .all()
    )
    for rec in pending_records:
        rec.review_state = "in_review"
        gda_service._log(db, rec, "review_assign", actor)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ResourceConflictError(
            "Batch", "one or more genes were assigned concurrently; please try again"
        ) from exc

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
    open_count = (
        db.query(func.count(ReviewAssignment.id))
        .filter(ReviewAssignment.reviewer_id == reviewer.id, ReviewAssignment.state == "assigned")
        .scalar()
        or 0
    )
    if open_count > 0:
        raise ResourceConflictError(
            "Batch", "finish your current open batch before pulling the next one"
        )

    groups = list(reviewer.clinical_groups or [])
    if clinical_group is not None:
        if clinical_group not in CLINICAL_GROUPS:
            raise DomainValidationError("clinical_group", f"unknown group '{clinical_group}'")
        if groups and clinical_group not in groups and reviewer.role != "admin":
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
        if _select_batch_genes(db, clinical_group=group, exclude_reviewer_id=reviewer.id, limit=1):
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

    eligible = (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            User.role.in_(("reviewer", "curator", "admin")),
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
            db, clinical_group=clinical_group, exclude_reviewer_id=candidate.id, limit=1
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
        raise GeneNotFoundError(f"User {payload.reviewer_id} not found")
    if not reviewer.is_active or reviewer.role not in ("reviewer", "curator", "admin"):
        raise DomainValidationError(
            "reviewer_id", "target user must be an active reviewer, curator, or admin"
        )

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
            GDA.status == "published",
            GDA.approval_kind == "ai",
            GDA.human_reviewed_at.is_(None),
            GDA.review_state.is_(None),
        )
        .order_by(GDA.id.asc())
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

    last_batch = (
        db.query(func.max(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer.id)
        .scalar()
        or 0
    )
    batch_number = last_batch + 1
    now = datetime.now(UTC)
    due_at = now + timedelta(days=payload.due_days)

    for g in ordered_genes:
        db.add(
            ReviewAssignment(
                batch_number=batch_number,
                clinical_group=group_by_gene[g.id],
                reviewer_id=reviewer.id,
                gene_id=g.id,
                state="assigned",
                assigned_at=now,
                due_at=due_at,
            )
        )

    for rec in pending_records:
        rec.review_state = "in_review"
        gda_service._log(db, rec, "review_assign", admin)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ResourceConflictError(
            "Batch", "one or more genes were assigned concurrently; please try again"
        ) from exc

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


def submit_review(
    db: Session,
    association_id: int,
    payload: SubmitReviewRequest,
    reviewer: User,
) -> SubmittedReviewResponse:
    """Validate and record an expert review decision with stale-edit protection and event log."""
    record = gda_service._locked(db, association_id)
    gda_service._require_status(record, "published")
    if (
        record.approval_kind != "ai"
        or record.human_reviewed_at is not None
        or record.review_state != "in_review"
    ):
        raise ResourceConflictError(
            "Association", "association is not an AI-approved record awaiting expert review"
        )
    if reviewer.username == gda_service.IMPORT_USERNAME:
        raise PermissionDeniedError("a domain expert reviewer", "submitting a review")
    gda_service._require_reviewer(record, reviewer)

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

    if payload.decision == "release":
        record.human_reviewed_at = now
        record.human_reviewer_id = reviewer.id
        record.review_state = None
        gda_service._log(db, record, "review_release", reviewer)
    elif payload.decision == "release_minor_edits":
        record.review_state = "changes_requested"
        gda_service._log(db, record, "review_minor_edits", reviewer)
    elif payload.decision == "do_not_release":
        record.review_state = "under_discussion"
        gda_service._log(db, record, "review_discuss", reviewer)
    else:  # outside_expertise: return still-in-review associations of this gene to the pool
        assignment.state = "declined"
        assignment.completed_at = now
        open_siblings = (
            db.query(GDA)
            .filter(
                GDA.gene_id == record.gene_id,
                GDA.status == "published",
                GDA.approval_kind == "ai",
                GDA.human_reviewed_at.is_(None),
                GDA.review_state == "in_review",
            )
            .with_for_update()
            .all()
        )
        for sibling in open_siblings:
            sibling.review_state = None
            gda_service._log(db, sibling, "review_decline", reviewer)
        if record not in open_siblings:
            gda_service._log(db, record, "review_decline", reviewer)

    if payload.decision != "outside_expertise":
        still_pending = (
            db.query(func.count(GDA.id))
            .filter(
                GDA.gene_id == record.gene_id,
                GDA.status == "published",
                GDA.approval_kind == "ai",
                GDA.human_reviewed_at.is_(None),
                GDA.review_state == "in_review",
            )
            .scalar()
            or 0
        )
        if still_pending == 0:
            assignment.state = "completed"
            assignment.completed_at = now

    db.commit()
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


def get_my_queue(db: Session, reviewer: User) -> MyQueueResponse:
    """Return the reviewer's current open batch (or latest batch if all done)."""
    open_batch_num = (
        db.query(func.min(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer.id, ReviewAssignment.state == "assigned")
        .scalar()
    )
    batch_num = open_batch_num or (
        db.query(func.max(ReviewAssignment.batch_number))
        .filter(ReviewAssignment.reviewer_id == reviewer.id)
        .scalar()
    )
    groups = list(reviewer.clinical_groups or [])
    if batch_num is None:
        return MyQueueResponse(
            can_pull_next=bool(groups),
            available_groups=groups,
        )

    assignments = (
        db.query(ReviewAssignment)
        .options(selectinload(ReviewAssignment.gene))
        .filter(
            ReviewAssignment.reviewer_id == reviewer.id,
            ReviewAssignment.batch_number == batch_num,
        )
        .order_by(ReviewAssignment.id.asc())
        .all()
    )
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
        rows=rows,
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
        )
        .order_by(ReviewAssignment.id.asc())
        .all()
    )
    batch_ids = [row[0] for row in batch_rows]
    batch_position = batch_ids.index(assignment.id) + 1 if assignment.id in batch_ids else 1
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
    by_assoc = {
        r.association_id: ExistingReviewSummary(
            id=r.id,
            association_id=r.association_id,
            checks=ReviewChecks(**r.checks),
            score=r.score,
            decision=r.decision,
            comment=r.comment,
            created_at=r.created_at,
        )
        for r in rev_rows
    }

    return GeneReviewContextResponse(
        assigned=(assignment.state == "assigned"),
        assignment_id=assignment.id,
        batch_number=assignment.batch_number,
        batch_position=batch_position,
        batch_total=len(batch_ids),
        clinical_group=assignment.clinical_group,
        assignment_state=assignment.state,
        next_gene_symbol=next_gene_symbol,
        reviews_by_association=by_assoc,
    )


def get_admin_overview(db: Session) -> AdminReviewOverviewResponse:
    """Admin dashboard metrics: counts, needs-attention records, and per-group progress."""
    ai_published = (
        db.query(GDA)
        .options(selectinload(GDA.gene), selectinload(GDA.human_reviewer))
        .filter(GDA.status == "published", GDA.approval_kind == "ai")
        .all()
    )
    total_ai_associations = len(ai_published)
    total_ai_genes = len({r.gene_id for r in ai_published})
    human_reviewed = sum(1 for r in ai_published if r.human_reviewed_at is not None)
    under_discussion = sum(1 for r in ai_published if r.review_state == "under_discussion")

    open_assignments = db.query(ReviewAssignment).filter(ReviewAssignment.state == "assigned").all()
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
            gene_symbol=r.gene.approved_symbol,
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
            key=lambda x: (x.review_state != "under_discussion", x.gene.approved_symbol),
        )
    ]

    # Per-group summary
    active_reviewers = (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            User.role.in_(("reviewer", "curator", "admin")),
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
        g_records = [
            r for r in ai_published if (r.clinical_group or {}).get("primary") == group_key
        ]
        g_genes = {r.gene_id for r in g_records}
        g_released = sum(1 for r in g_records if r.human_reviewed_at is not None)
        g_unassigned_genes = {
            r.gene_id
            for r in g_records
            if r.human_reviewed_at is None
            and r.review_state is None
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
