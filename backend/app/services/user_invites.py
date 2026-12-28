"""Shared user account provisioning and set-password invite helper."""

import re
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.services.gene_curator_client import GeneCuratorProvisionResult

from app.core.email import email_enabled
from app.core.exceptions import ResourceConflictError
from app.core.security import (
    generate_password_reset_token,
    get_password_hash,
    hash_reset_token,
)
from app.models.expert_review import UserIdentity
from app.models.user import RESERVED_USERNAMES, User

INVITE_VALID_DAYS = 7


def unique_username(db: Session, email: str, fallback: str = "curator") -> str:
    base = (re.sub(r"[^a-z0-9._-]", "", email.split("@")[0].lower()) or fallback)[:40]
    name, n = base, 1
    while name in RESERVED_USERNAMES or db.query(User.id).filter(User.username == name).first():
        n += 1
        name = f"{base}{n}"
    return name


# Key in UserIdentity.external_metadata: the unproven address a sign-in opened the account with.
# It outlives later sign-ins, and its holder cannot remove it.
OPENED_WITH_EMAIL = "opened_with_unverified_email"


def _opening_identity(db: Session, user: User) -> UserIdentity | None:
    identity: UserIdentity | None = (
        db.query(UserIdentity)
        .filter(
            UserIdentity.user_id == user.id,
            UserIdentity.external_metadata.has_key(OPENED_WITH_EMAIL),
        )
        .first()
    )
    return identity


def opened_on_unverified_email(db: Session, user: User) -> bool:
    """True for an account a Gene Curator sign-in opened without proving the email address."""
    return _opening_identity(db, user) is not None


def release_disowned_identity(db: Session, user: User) -> None:
    """Free the Gene Curator subject when an admin separates this account from the address.

    Call it only when the email just changed. If the account is inactive too, the address's
    owner can then link the same Gene Curator account to a new KGDB account. Deactivating alone
    keeps the subject, whatever happened to the email before, so a blocked person cannot sign in
    to a fresh account. The row stays and marks the account.
    """
    identity = _opening_identity(db, user)
    if identity is None or user.is_active:
        return
    released = f"released:{identity.id}"
    opened_with = identity.external_metadata[OPENED_WITH_EMAIL]
    if identity.subject == released or user.email.lower() == opened_with.lower():
        return
    identity.external_metadata = {
        **identity.external_metadata,
        "released_subject": identity.subject,
    }
    identity.subject = released


def hand_over_to_address_owner(db: Session, user: User) -> bool:
    """Give an account opened on an unproven address to the person who proved to own it.

    Call it only for somebody who opened a link mailed to the account's address, with the user
    row locked. Nothing of whoever opened the account may stay: not the identities they could
    sign in with again, nor their role, name and ORCID. If it was the same person all along,
    they can link Gene Curator again from their profile, and an admin can restore the role.

    A deactivated account stays as it is, so that a blocked person cannot free their identity.
    Returns whether the account was handed over.
    """
    if not user.is_active or not opened_on_unverified_email(db, user):
        return False
    db.query(UserIdentity).filter(UserIdentity.user_id == user.id).delete()
    user.role = "viewer"
    user.full_name = user.orcid = user.affiliation = user.clinical_groups = None
    user.display_consent = False
    user.is_verified = True
    return True


def refuse_unproven_account(db: Session, user: User) -> None:
    """Refuse to vouch for or promote an account somebody else may hold.

    Dropping its identity would not be enough: the holder's open session would get the new role
    and could link again. A new account, whose password link goes to the address, is safe.
    """
    if opened_on_unverified_email(db, user):
        by_reset = (
            ". Or ask them to reset its password by email: that proves the address and leaves "
            "the account to them alone"
            if user.is_active and email_enabled()
            else ""
        )
        raise ResourceConflictError(
            "User",
            f"{user.email} belongs to an account opened through Gene Curator without a verified "
            "email address, so it may not be this person's. Delete that account (or, if other "
            "records refer to it, first deactivate it and then change its email address, in that "
            f"order), then invite the person again{by_reset}",
        )


def renew_invite_token(user: User) -> str:
    """Give the account a new set-password token, which replaces any earlier link."""
    invite_token = generate_password_reset_token()
    user.password_reset_token = hash_reset_token(invite_token)
    user.password_reset_expires = datetime.now(UTC) + timedelta(days=INVITE_VALID_DAYS)
    return invite_token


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
        )
        invite_token = renew_invite_token(user)
        db.add(user)
        db.flush()
        return user, invite_token, True

    if not user.is_active:
        raise ResourceConflictError(
            "User",
            f"{user.email} belongs to a deactivated account. Activate it in the user management, "
            "then invite the person again",
        )

    # Whatever its role: the invited person's name, ORCID and groups must not go to a stranger
    refuse_unproven_account(db, user)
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


def invite_to_gene_curator(
    db: Session,
    user: User,
    *,
    role: str = "reviewer",
    auto_accept: bool = True,
) -> "GeneCuratorProvisionResult":
    """Provision a Gene Curator account for ``user``; a new one may sign in to KGDB at once.

    An account that existed before was found by its self-declared ORCID or email, so it may be
    somebody else's: its owner links it from the KGDB profile instead (status ``link_required``).
    """
    from app.services import gene_curator_client

    result = gene_curator_client.provision_scope_member(
        email=user.email,
        full_name=user.full_name,
        orcid=user.orcid,
        affiliation=user.affiliation,
        role=role,
        auto_accept=auto_accept,
    )
    if not result.gc_user_id:
        return result
    linked_user_id = (
        db.query(UserIdentity.user_id)
        .filter(
            UserIdentity.provider == "gene_curator",
            UserIdentity.subject == result.gc_user_id,
        )
        .scalar()
    )
    if linked_user_id == user.id:
        return result
    if linked_user_id is not None or not result.created:
        detail = (
            "Gene Curator added an existing account with this email address or ORCID to the scope; "
            "check there that it is this person's. "
        )
        detail += (
            "It is linked to another KGDB account."
            if linked_user_id is not None
            else "It is not linked to KGDB yet: they sign in to KGDB with their password and link "
            "it from their profile."
        )
        return replace(result, status="link_required", detail=detail)
    db.add(
        UserIdentity(
            user_id=user.id,
            provider="gene_curator",
            subject=result.gc_user_id,
            email=user.email,
            external_metadata={"role": role, "status": result.status},
        )
    )
    db.flush()
    return result
