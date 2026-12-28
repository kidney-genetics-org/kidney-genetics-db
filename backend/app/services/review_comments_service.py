"""Threaded, evidence-row-anchored internal review comments for curated associations."""

from textwrap import shorten

from fastapi import HTTPException
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.core.exceptions import (
    PermissionDeniedError,
)
from app.core.exceptions import (
    ValidationError as DomainValidationError,
)
from app.core.logging import get_logger
from app.models.expert_review import GdaReviewComment
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.user import User
from app.schemas.expert_review import (
    ReviewCommentCreateRequest,
    ReviewCommentResponse,
    ReviewCommentUpdateRequest,
)
from app.services import gene_curator_client

logger = get_logger(__name__)

GC_COMMENT_MAX = 2000  # Gene Curator's limit, which push_review_comment cuts at


def _author_name(user: User | None) -> str:
    if user is None:
        return "Reviewer"
    return user.full_name or user.username


def _to_response(comment: GdaReviewComment, viewer: User) -> ReviewCommentResponse:
    return ReviewCommentResponse(
        id=comment.id,
        association_id=comment.association_id,
        parent_id=comment.parent_id,
        anchor_path=comment.anchor_path,
        author_id=comment.author_id,
        author_name=_author_name(comment.author),
        author_role=comment.author.role if comment.author else "reviewer",
        body=comment.body,
        status=comment.status,
        external_comment_id=comment.external_comment_id,
        can_edit=(comment.author_id == viewer.id),
        created_at=comment.created_at,
        updated_at=comment.updated_at,
    )


def _mirror_body(author: User, body: str, gene_symbol: str, reply_to: str | None) -> str:
    """The comment as sent to Gene Curator, saying so when it is too long to send whole.

    `reply_to` is a parent Gene Curator does not (yet) have: the reply arrives there as a new
    thread, so it names what it answers.
    """
    quoted = ""
    if reply_to:  # the quote must not be able to close itself or the bracket
        quote = shorten(reply_to, 120, placeholder="...").translate(str.maketrans('"[]', "'()"))
        quoted = f' in reply to "{quote}"'
    text = f"[{_author_name(author)} via KGDB{quoted}] {body}"
    if len(text) <= GC_COMMENT_MAX:
        return text
    note = (
        " [... shortened; full comment in KGDB: "
        f"{settings.SITE_URL}/curation/associations/{gene_symbol}]"
    )
    return text[: GC_COMMENT_MAX - len(note)] + note


def _get_association_or_404(db: Session, association_id: int) -> GDA:
    assoc = db.query(GDA).filter(GDA.id == association_id).first()
    if assoc is None:
        raise HTTPException(status_code=404, detail=f"Association {association_id} not found")
    return assoc


def list_association_comments(
    db: Session, association_id: int, viewer: User
) -> list[ReviewCommentResponse]:
    """Return all internal review comments for an association in chronological order."""
    _get_association_or_404(db, association_id)
    rows = (
        db.query(GdaReviewComment)
        .options(selectinload(GdaReviewComment.author))
        .filter(GdaReviewComment.association_id == association_id)
        .order_by(GdaReviewComment.created_at.asc(), GdaReviewComment.id.asc())
        .all()
    )
    return [_to_response(row, viewer) for row in rows]


def create_association_comment(
    db: Session,
    association_id: int,
    payload: ReviewCommentCreateRequest,
    author: User,
) -> ReviewCommentResponse:
    """Create a threaded, optionally row-anchored internal review comment."""
    assoc = _get_association_or_404(db, association_id)

    parent_external_id: str | None = None
    unmirrored_parent: str | None = None
    anchor_path = payload.anchor_path
    if payload.parent_id is not None:
        parent = db.query(GdaReviewComment).filter(GdaReviewComment.id == payload.parent_id).first()
        if parent is None or parent.association_id != association_id:
            raise DomainValidationError(
                field="parent_id",
                reason="Parent comment does not belong to this association",
            )
        parent_external_id = parent.external_comment_id
        if parent_external_id is None:  # its sync failed or is still running
            unmirrored_parent = f"{_author_name(parent.author)}: {parent.body}"
        if anchor_path is None:
            anchor_path = parent.anchor_path

    external_id = assoc.external_id
    mirror = _mirror_body(author, payload.body, assoc.gene.approved_symbol, unmirrored_parent)
    comment = GdaReviewComment(
        association_id=association_id,
        parent_id=payload.parent_id,
        anchor_path=anchor_path,
        author_id=author.id,
        body=payload.body,
        status="open",
    )
    db.add(comment)
    db.flush()
    comment_id = comment.id
    db.commit()  # also gives the connection back during the HTTP call

    # Best-effort mirror to Gene Curator when configured, only once the comment is stored: it can
    # neither lose a KGDB comment nor leave one in Gene Curator that KGDB does not have.
    try:
        external_comment_id = gene_curator_client.push_review_comment(
            external_id=external_id,
            item_path=anchor_path or "general",
            body=mirror,
            parent_external_id=parent_external_id,
        )
    except Exception as exc:
        logger.sync_warning(
            "Gene Curator comment sync failed", comment_id=comment_id, error=str(exc)
        )
        external_comment_id = None
    if external_comment_id:
        db.query(GdaReviewComment).filter(GdaReviewComment.id == comment_id).update(
            {
                "external_comment_id": external_comment_id,
                "updated_at": GdaReviewComment.updated_at,  # not an edit
            },
            synchronize_session=False,
        )
        db.commit()
    db.refresh(comment)
    comment.author = author
    return _to_response(comment, author)


def update_review_comment(
    db: Session,
    comment_id: int,
    payload: ReviewCommentUpdateRequest,
    actor: User,
) -> ReviewCommentResponse:
    """Edit body (author only) or toggle resolved/open status (reviewer/curator/admin)."""
    if payload.body is None and payload.status is None:
        raise DomainValidationError(field="body", reason="Provide body and/or status")

    comment = (
        db.query(GdaReviewComment)
        .options(selectinload(GdaReviewComment.author))
        .filter(GdaReviewComment.id == comment_id)
        .first()
    )
    if comment is None:
        raise HTTPException(status_code=404, detail=f"Comment {comment_id} not found")

    if payload.body is not None:
        if comment.author_id != actor.id:
            raise PermissionDeniedError("the comment author", "editing this comment")
        comment.body = payload.body

    if payload.status is not None:
        comment.status = payload.status

    db.commit()
    db.refresh(comment)
    return _to_response(comment, actor)
