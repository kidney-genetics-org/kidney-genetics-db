"""Expert review endpoints (reviewer queue + admin invitation and batch management)."""

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import require_admin, require_any_role
from app.core.email import email_enabled
from app.core.exceptions import GeneNotFoundError
from app.models.user import User
from app.schemas.expert_review import (
    AdminReviewOverviewResponse,
    AssignGenesRequest,
    BatchAssignResponse,
    FederationStatusResponse,
    GeneReviewContextResponse,
    InviteReviewerRequest,
    InviteReviewerResponse,
    MyQueueResponse,
    OpenAssignmentItem,
    OpenCountResponse,
    ProvisionGeneCuratorRequest,
    ProvisionGeneCuratorResponse,
    PullBatchRequest,
    ReleaseAssignmentRequest,
    ReleaseAssignmentResponse,
    ReviewCommentCreateRequest,
    ReviewCommentResponse,
    ReviewCommentUpdateRequest,
    SubmitReviewRequest,
    SubmittedReviewResponse,
)
from app.services import (
    expert_review_service,
    gene_curator_client,
    notifications,
    review_comments_service,
    user_invites,
)

router = APIRouter()
admin_router = APIRouter()

# The same set the service assigns to, so nobody is given a gene they may not review
require_reviewer = require_any_role(*expert_review_service.REVIEWER_ROLES)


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


@router.get(
    "/associations/{association_id}/comments",
    response_model=list[ReviewCommentResponse],
)
def list_association_comments(
    association_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(require_any_role("reviewer", "curator", "admin")),
) -> list[ReviewCommentResponse]:
    """List internal threaded review comments for an association (never public)."""
    return review_comments_service.list_association_comments(db, association_id, actor)


@router.post(
    "/associations/{association_id}/comments",
    response_model=ReviewCommentResponse,
    status_code=201,
)
def create_association_comment(
    association_id: int,
    body: ReviewCommentCreateRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_any_role("reviewer", "curator", "admin")),
) -> ReviewCommentResponse:
    """Post an internal review comment anchored to an evidence section/row or reply."""
    return review_comments_service.create_association_comment(db, association_id, body, actor)


@router.patch(
    "/comments/{comment_id}",
    response_model=ReviewCommentResponse,
)
def update_review_comment(
    comment_id: int,
    body: ReviewCommentUpdateRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_any_role("reviewer", "curator", "admin")),
) -> ReviewCommentResponse:
    """Edit comment body (author only) or resolve/reopen a review comment."""
    return review_comments_service.update_review_comment(db, comment_id, body, actor)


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


@admin_router.post(
    "/assign-genes",
    response_model=BatchAssignResponse,
    status_code=201,
)
def assign_genes(
    body: AssignGenesRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> BatchAssignResponse:
    """Admin: assign an explicit list of unassigned AI-pending genes to a reviewer."""
    return expert_review_service.admin_assign_genes(db, body, admin)


@admin_router.get("/assignments", response_model=list[OpenAssignmentItem])
def list_open_assignments(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> list[OpenAssignmentItem]:
    """Admin: every open assignment, the longest-due first."""
    return expert_review_service.list_open_assignments(db)


@admin_router.post("/assignments/{assignment_id}/release", response_model=ReleaseAssignmentResponse)
def release_assignment(
    assignment_id: int,
    body: ReleaseAssignmentRequest | None = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ReleaseAssignmentResponse:
    """Admin: return an assigned gene to the pool, or reassign it to another reviewer."""
    return expert_review_service.admin_release_assignment(
        db, assignment_id, body or ReleaseAssignmentRequest(), admin
    )


@admin_router.get("/federation-status", response_model=FederationStatusResponse)
def federation_status(
    _: User = Depends(require_admin),
) -> FederationStatusResponse:
    """Report which Gene Curator federation features are configured on this server."""
    return FederationStatusResponse(
        oauth_enabled=gene_curator_client.is_oauth_configured(),
        provisioning_enabled=gene_curator_client.is_provisioning_configured(),
        comment_sync_enabled=gene_curator_client.is_comment_sync_configured(),
        gene_curator_url=gene_curator_client.public_base_url(),
    )


@admin_router.post(
    "/users/{user_id}/provision-gene-curator",
    response_model=ProvisionGeneCuratorResponse,
)
def provision_user_gene_curator(
    user_id: int,
    body: ProvisionGeneCuratorRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> ProvisionGeneCuratorResponse:
    """Admin: create or link a Gene Curator scope account for an existing KGDB user."""
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise GeneNotFoundError(f"User {user_id} not found")

    result = user_invites.invite_to_gene_curator(
        db,
        user,
        role=body.role,
        auto_accept=body.auto_accept,
    )
    db.commit()

    if result.setup_url and email_enabled():
        notifications.send_transactional(
            user.email,
            "[Kidney-Genetics] Your Gene Curator account is ready",
            (
                f"Hello {user.full_name or user.username},\n\n"
                "A Gene Curator account has been provisioned and linked to your "
                "Kidney-Genetics Database account so you can curate or update evidence directly.\n\n"
                f"Set your Gene Curator password within 7 days:\n{result.setup_url}\n"
            ),
            background_tasks,
        )

    return ProvisionGeneCuratorResponse(
        user_id=user.id,
        status=result.status,
        gc_user_id=result.gc_user_id,
        created=result.created,
        setup_url=result.setup_url if not email_enabled() else None,
        detail=result.detail,
    )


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

    gc_result = None
    if body.provision_gene_curator:
        gc_result = user_invites.invite_to_gene_curator(
            db, user, role=body.gene_curator_role, auto_accept=True
        )

    db.commit()
    db.refresh(user)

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
    if gc_result and gc_result.setup_url:
        text += (
            "\nA linked Gene Curator account was also created for you. "
            f"Set its password here:\n{gc_result.setup_url}\n"
        )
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
    gc_setup_url = (
        gc_result.setup_url if (gc_result and gc_result.setup_url and not email_enabled()) else None
    )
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
        gene_curator_status=gc_result.status if gc_result else None,
        gene_curator_user_id=gc_result.gc_user_id if gc_result else None,
        gene_curator_setup_url=gc_setup_url,
        gene_curator_detail=gc_result.detail if gc_result else None,
    )
