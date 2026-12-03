"""Expert review endpoints (reviewer queue + admin invitation and batch management)."""

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import require_admin, require_reviewer
from app.core.email import email_enabled
from app.models.user import User
from app.schemas.expert_review import (
    AdminReviewOverviewResponse,
    BatchAssignResponse,
    GeneReviewContextResponse,
    InviteReviewerRequest,
    InviteReviewerResponse,
    MyQueueResponse,
    OpenCountResponse,
    PullBatchRequest,
    SubmitReviewRequest,
    SubmittedReviewResponse,
)
from app.services import expert_review_service, notifications, user_invites

router = APIRouter()
admin_router = APIRouter()


@router.get("/my-queue", response_model=MyQueueResponse)
def my_queue(
    db: Session = Depends(get_db),
    reviewer: User = Depends(require_reviewer),
) -> MyQueueResponse:
    """Return the signed-in reviewer's current batch queue."""
    return expert_review_service.get_my_queue(db, reviewer)


@router.get("/my-queue/count", response_model=OpenCountResponse)
def my_queue_count(
    db: Session = Depends(get_db),
    reviewer: User = Depends(require_reviewer),
) -> OpenCountResponse:
    """Return count of open assigned genes for the header badge."""
    return OpenCountResponse(open_genes=expert_review_service.get_open_count(db, reviewer))


@router.post("/batches/pull", response_model=BatchAssignResponse, status_code=201)
def pull_batch(
    body: PullBatchRequest | None = None,
    db: Session = Depends(get_db),
    reviewer: User = Depends(require_reviewer),
) -> BatchAssignResponse:
    """Pull the next 10-gene batch once the reviewer's current batch is finished."""
    group = body.clinical_group if body else None
    return expert_review_service.pull_next_batch(db, reviewer, clinical_group=group)


@router.get("/genes/{symbol}", response_model=GeneReviewContextResponse)
def gene_review_context(
    symbol: str,
    db: Session = Depends(get_db),
    reviewer: User = Depends(require_reviewer),
) -> GeneReviewContextResponse:
    """Return the signed-in reviewer's assignment context and own reviews for a gene."""
    return expert_review_service.get_gene_context(db, symbol, reviewer)


@router.post(
    "/associations/{association_id}",
    response_model=SubmittedReviewResponse,
    status_code=201,
)
def submit_review(
    association_id: int,
    body: SubmitReviewRequest,
    db: Session = Depends(get_db),
    reviewer: User = Depends(require_reviewer),
) -> SubmittedReviewResponse:
    """Submit an expert review decision on an assigned AI-curated association."""
    return expert_review_service.submit_review(db, association_id, body, reviewer)


@admin_router.get("/overview", response_model=AdminReviewOverviewResponse)
def admin_overview(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> AdminReviewOverviewResponse:
    """Admin overview: counts, needs-attention items, and per-group progress."""
    return expert_review_service.get_admin_overview(db)


@admin_router.post(
    "/groups/{clinical_group}/assign-next-batch",
    response_model=BatchAssignResponse,
    status_code=201,
)
def assign_next_batch(
    clinical_group: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> BatchAssignResponse:
    """Admin: assign the next 10-gene batch to the least-loaded reviewer in `clinical_group`."""
    return expert_review_service.admin_assign_next_batch(db, clinical_group, admin)


@admin_router.post("/invite", response_model=InviteReviewerResponse, status_code=201)
def invite_reviewer(
    body: InviteReviewerRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> InviteReviewerResponse:
    """Admin: invite a domain expert reviewer and email a set-password link."""
    user, invite_token, created = user_invites.create_or_update_invited_user(
        db,
        email=str(body.email),
        full_name=body.full_name,
        role="reviewer",
        orcid=body.orcid,
        affiliation=body.affiliation,
        clinical_groups=list(body.clinical_groups),
        fallback_username="reviewer",
    )
    db.commit()
    db.refresh(user)

    # Phase 1 seam: no-op in Phase 0, sends Gene Curator scope invite in Phase 1.
    user_invites.invite_to_gene_curator(user.email, list(user.clinical_groups or []))

    link = f"{settings.SITE_URL}/reset-password?token={invite_token}" if invite_token else None
    groups_str = ", ".join(body.clinical_groups)
    text = (
        f"Hello {user.full_name or user.username},\n\n"
        f"You have been invited as an expert reviewer for the Kidney-Genetics Database "
        f"(clinical group(s): {groups_str}).\n"
    )
    if link:
        text += (
            f"\nSet your password within {user_invites.INVITE_VALID_DAYS} days to sign in:\n"
            f"{link}\n"
        )
    else:
        text += f"\nSign in with your existing account: {settings.SITE_URL}/login\n"
    text += (
        f"\nOnce signed in, open {settings.SITE_URL}/reviews to view your review queue "
        f"and {settings.SITE_URL}/profile to manage public reviewer credit.\n"
    )
    notifications.send_transactional(
        user.email,
        "[Kidney-Genetics] You are invited as an expert reviewer",
        text,
        background_tasks,
    )
    invite_url = link if not email_enabled() else None
    return InviteReviewerResponse(
        user_id=user.id,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        role=user.role,
        orcid=user.orcid,
        affiliation=user.affiliation,
        clinical_groups=list(user.clinical_groups or []),
        created=created,
        invite_url=invite_url,
    )
