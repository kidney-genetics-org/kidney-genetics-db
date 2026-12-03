"""Shared user account provisioning and set-password invite helper."""

import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.security import (
    generate_password_reset_token,
    get_password_hash,
    hash_reset_token,
)
from app.models.user import User

INVITE_VALID_DAYS = 7


def unique_username(db: Session, email: str, fallback: str = "curator") -> str:
    base = (re.sub(r"[^a-z0-9._-]", "", email.split("@")[0].lower()) or fallback)[:40]
    name, n = base, 1
    while db.query(User.id).filter(User.username == name).first():
        n += 1
        name = f"{base}{n}"
    return name


def create_or_update_invited_user(
    db: Session,
    *,
    email: str,
    full_name: str,
    role: str,
    orcid: str | None = None,
    affiliation: str | None = None,
    clinical_groups: list[str] | None = None,
    fallback_username: str = "curator",
) -> tuple[User, str | None, bool]:
    """Create an invited user with a 7-day set-password token, or enrich an existing account.

    Returns ``(user, raw_invite_token_or_none, created)``. Does not commit.
    """
    user = db.query(User).filter(func.lower(User.email) == email.lower()).first()
    if user is None:
        invite_token = generate_password_reset_token()
        user = User(
            email=email,
            username=unique_username(db, email, fallback=fallback_username),
            hashed_password=get_password_hash(secrets.token_urlsafe(32)),
            full_name=full_name,
            orcid=orcid,
            affiliation=affiliation,
            clinical_groups=sorted(set(clinical_groups)) if clinical_groups else None,
            role=role,
            is_active=True,
            is_verified=True,
            is_admin=False,
            password_reset_token=hash_reset_token(invite_token),
            password_reset_expires=datetime.now(UTC) + timedelta(days=INVITE_VALID_DAYS),
        )
        db.add(user)
        db.flush()
        return user, invite_token, True

    # Never downgrade an existing admin or curator when inviting as reviewer.
    if user.role == "viewer" and role in ("curator", "reviewer"):
        user.role = role
    if full_name and not user.full_name:
        user.full_name = full_name
    if orcid and not user.orcid:
        user.orcid = orcid
    if affiliation and not user.affiliation:
        user.affiliation = affiliation
    if clinical_groups:
        merged = sorted(set(user.clinical_groups or []) | set(clinical_groups))
        user.clinical_groups = merged
    db.flush()
    return user, None, False


def invite_to_gene_curator(email: str, clinical_groups: list[str]) -> None:
    """Phase 1 seam: send a Gene Curator scope invitation for the same email.

    shortcut: Phase 0 does not call Gene Curator; wire the invitations API call here in Phase 1.
    """
    _ = (email, clinical_groups)
