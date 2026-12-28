"""Schemas for expert review invitations, queues, review submission, and admin dashboard."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.orcid import validate_orcid
from app.schemas.auth import ClinicalGroupKey
from app.schemas.gene_disease_association import RelationshipType

ReviewDecisionType = Literal[
    "release",
    "release_minor_edits",
    "do_not_release",
    "outside_expertise",
]
ReviewStateType = Literal["in_review", "changes_requested", "under_discussion"]


class InviteReviewerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(..., min_length=1, max_length=255)
    email: EmailStr
    orcid: str | None = Field(None, max_length=19)
    affiliation: str | None = Field(None, max_length=300)
    clinical_groups: list[ClinicalGroupKey] = Field(..., min_length=1)
    provision_gene_curator: bool = False
    gene_curator_role: Literal["reviewer", "curator", "viewer"] = "reviewer"

    @field_validator("full_name", "affiliation")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None

    @field_validator("full_name")
    @classmethod
    def _non_empty_name(cls, v: str | None) -> str:
        if not v:
            raise ValueError("Full name is required")
        return v

    @field_validator("orcid")
    @classmethod
    def _check_orcid(cls, v: str | None) -> str | None:
        return validate_orcid(v)


class InviteReviewerResponse(BaseModel):
    user_id: int
    email: str
    username: str
    full_name: str | None
    role: str
    orcid: str | None
    affiliation: str | None
    clinical_groups: list[str]
    created: bool
    invite_url: str | None = None
    gene_curator_status: str | None = None
    gene_curator_user_id: str | None = None
    gene_curator_setup_url: str | None = None
    gene_curator_detail: str | None = None


class ProvisionGeneCuratorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["reviewer", "curator", "viewer"] = "reviewer"
    auto_accept: bool = True


class ProvisionGeneCuratorResponse(BaseModel):
    user_id: int
    status: str
    gc_user_id: str | None = None
    created: bool = False
    setup_url: str | None = None
    detail: str | None = None


class FederationStatusResponse(BaseModel):
    oauth_enabled: bool
    provisioning_enabled: bool
    comment_sync_enabled: bool
    gene_curator_url: str | None = None


CommentStatusType = Literal["open", "resolved"]


class ReviewCommentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(..., min_length=1, max_length=5000)
    anchor_path: str | None = Field(None, max_length=200)
    parent_id: int | None = None

    @field_validator("body")
    @classmethod
    def _clean_body(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Comment cannot be empty")
        return cleaned

    @field_validator("anchor_path")
    @classmethod
    def _clean_anchor(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class ReviewCommentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str | None = Field(None, min_length=1, max_length=5000)
    status: CommentStatusType | None = None

    @field_validator("body")
    @classmethod
    def _clean_body(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Comment cannot be empty")
        return cleaned


class ReviewCommentResponse(BaseModel):
    id: int
    association_id: int
    parent_id: int | None = None
    anchor_path: str | None = None
    author_id: int
    author_name: str
    author_role: str
    body: str
    status: CommentStatusType
    external_comment_id: str | None = None
    can_edit: bool = False
    created_at: datetime
    updated_at: datetime


class ReviewChecks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity: bool = False
    lumping_splitting: bool = False
    evidence: bool = False
    classification: bool = False
    kidney_phenotype: bool = False
    summary: bool = False


class SubmitReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: datetime
    checks: ReviewChecks
    score: int | None = Field(None, ge=0, le=10)
    decision: ReviewDecisionType
    comment: str | None = Field(None, max_length=5000)
    time_spent_seconds: int | None = Field(None, ge=0, le=86400)


class SubmittedReviewResponse(BaseModel):
    id: int
    association_id: int
    assignment_id: int | None
    score: int | None
    decision: ReviewDecisionType
    comment: str | None
    checks: ReviewChecks
    time_spent_seconds: int | None
    created_at: datetime
    association_updated_at: datetime
    review_state: ReviewStateType | None
    human_reviewed_at: datetime | None
    assignment_state: str


class PullBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clinical_group: ClinicalGroupKey | None = None


class AssignGenesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer_id: int = Field(..., ge=1)
    gene_symbols: list[str] = Field(..., min_length=1, max_length=50)
    clinical_group: ClinicalGroupKey | None = None
    due_days: int = Field(default=21, ge=1, le=90)

    @field_validator("gene_symbols")
    @classmethod
    def _clean_symbols(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        cleaned: list[str] = []
        for raw in v:
            sym = raw.strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                cleaned.append(sym)
        if not cleaned:
            raise ValueError("At least one valid gene symbol is required")
        return cleaned


class BatchAssignResponse(BaseModel):
    batch_number: int
    clinical_group: str
    reviewer_id: int
    reviewer_name: str
    assigned_count: int
    gene_symbols: list[str]
    due_at: datetime


class OpenAssignmentItem(BaseModel):
    assignment_id: int
    gene_symbol: str
    reviewer_id: int
    reviewer_name: str
    reviewer_eligible: bool  # False: deactivated or without a reviewing role
    batch_number: int
    clinical_group: str
    assigned_at: datetime
    due_at: datetime
    overdue: bool


class ReleaseAssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reassign_to: int | None = Field(
        default=None, ge=1, description="Reviewer who takes the gene over"
    )
    due_days: int = Field(default=21, ge=1, le=90)


class ReleaseAssignmentResponse(BaseModel):
    assignment_id: int
    gene_symbol: str
    previous_reviewer_id: int
    previous_reviewer_name: str
    released_associations: int
    new_batch: BatchAssignResponse | None = None


class QueueAssociationItem(BaseModel):
    association_id: int
    disease_id: str
    disease_name: str
    relationship_type: RelationshipType
    risk_allele: str | None = None
    evidence_strength: str
    approval_kind: Literal["human", "ai"] | None = None
    approval_model: str | None = None
    human_reviewed_at: datetime | None = None
    human_reviewer_name: str | None = None
    review_state: ReviewStateType | None = None
    your_score: int | None = None
    your_decision: ReviewDecisionType | None = None


class QueueGeneRow(BaseModel):
    assignment_id: int
    gene_id: int
    gene_symbol: str
    state: Literal["assigned", "completed", "declined", "withdrawn"]  # withdrawn: earlier_rows only
    assigned_at: datetime
    due_at: datetime
    completed_at: datetime | None = None
    associations: list[QueueAssociationItem]


class MyQueueResponse(BaseModel):
    batch_number: int | None = None
    clinical_group: str | None = None
    total_genes: int = 0
    done_genes: int = 0
    open_genes: int = 0
    can_pull_next: bool = False
    available_groups: list[str] = []
    rows: list[QueueGeneRow] = []
    earlier_rows: list[QueueGeneRow] = []  # reviewed in other batches, newest first


class OpenCountResponse(BaseModel):
    open_genes: int


class ExistingReviewSummary(BaseModel):
    id: int
    association_id: int
    checks: ReviewChecks
    score: int | None
    decision: ReviewDecisionType
    comment: str | None
    created_at: datetime
    revision_blocked: str | None = None  # why the review can no longer be changed; null: it can


class GeneReviewContextResponse(BaseModel):
    assigned: bool
    assignment_id: int | None = None
    batch_number: int | None = None
    batch_position: int | None = None
    batch_total: int | None = None
    clinical_group: str | None = None
    assignment_state: str | None = None
    next_gene_symbol: str | None = None
    reviews_by_association: dict[int, ExistingReviewSummary] = {}


class AdminReviewStats(BaseModel):
    total_ai_associations: int
    total_ai_genes: int
    human_reviewed: int
    under_discussion: int
    open_batches: int
    open_genes: int


class NeedsAttentionItem(BaseModel):
    association_id: int
    gene_symbol: str
    disease_id: str
    disease_name: str
    external_url: str | None = None
    approval_kind: Literal["human", "ai"] | None = None
    approval_model: str | None = None
    human_reviewed_at: datetime | None = None
    human_reviewer_name: str | None = None
    review_state: ReviewStateType
    score: int | None = None
    reviewer_name: str | None = None
    comment: str | None = None
    reviewed_at: datetime | None = None


class AdminGroupRow(BaseModel):
    clinical_group: str
    reviewers: list[str]
    records: int
    genes: int
    released: int
    open_batches: int
    unassigned_genes: int


class AdminReviewOverviewResponse(BaseModel):
    stats: AdminReviewStats
    needs_attention: list[NeedsAttentionItem]
    groups: list[AdminGroupRow]
