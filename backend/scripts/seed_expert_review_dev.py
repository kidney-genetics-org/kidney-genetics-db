"""Local development seed script for Phase 0 expert review (fake reviewers only).

NEVER uses real emails or names. Refuses to run when ENVIRONMENT=production.

Usage:
    cd backend && uv run python scripts/seed_expert_review_dev.py --confirm
    cd backend && uv run python scripts/seed_expert_review_dev.py --confirm --clean
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func

from app.core.database import SessionLocal
from app.core.security import get_password_hash
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene_disease_association import (
    GeneDiseaseAssociation as GDA,
)
from app.models.gene_disease_association import (
    GeneDiseaseAssociationEvent as GDAEvent,
)
from app.models.user import User
from app.services import expert_review_service

FAKE_REVIEWERS = [
    {
        "username": "dev_reviewer_cystic",
        "email": "dev.reviewer.cystic@example.org",
        "full_name": "Dr. Alex Morgan (Dev)",
        "orcid": "0000-0002-1825-0097",
        "affiliation": "Example University Nephrology",
        "display_consent": True,
        "clinical_groups": ["cyst_cilio"],
    },
    {
        "username": "dev_reviewer_tubulo",
        "email": "dev.reviewer.tubulo@example.org",
        "full_name": "Dr. Sam Taylor (Dev)",
        "orcid": "0000-0001-5109-3700",
        "affiliation": "Demo Kidney Research Institute",
        "display_consent": True,
        "clinical_groups": ["tubulopathy", "nephrolithiasis"],
    },
    {
        "username": "dev_reviewer_glom",
        "email": "dev.reviewer.glom@example.org",
        "full_name": "Dr. Jordan Lee (Dev)",
        "orcid": "0000-0002-1694-233X",
        "affiliation": "Sample Renal Clinic",
        "display_consent": False,
        "clinical_groups": ["glomerulopathy", "complement", "cakut", "neoplasia"],
    },
]
DEV_PASSWORD = "DevReviewer!2026"


def _guard_env(confirm: bool) -> None:
    if os.getenv("ENVIRONMENT", "development").lower() == "production":
        raise SystemExit("Refusing to seed fake reviewers in production.")
    if not confirm:
        raise SystemExit("Pass --confirm to run the local dev expert-review seed.")


def clean_dev_seed() -> None:
    """Revert assignments, reviews, and association states created by fake dev reviewers."""
    usernames = [r["username"] for r in FAKE_REVIEWERS]
    with SessionLocal() as db:
        users = db.query(User).filter(User.username.in_(usernames)).all()
        user_ids = [u.id for u in users]
        if not user_ids:
            print("No fake dev reviewers found; nothing to clean.")
            return

        # Reset records touched by fake reviewers back to AI-pending
        assigned_gene_ids = [
            row[0]
            for row in db.query(ReviewAssignment.gene_id)
            .filter(ReviewAssignment.reviewer_id.in_(user_ids))
            .distinct()
            .all()
        ]
        reviewed_assoc_ids = [
            row[0]
            for row in db.query(GdaReview.association_id)
            .filter(GdaReview.reviewer_id.in_(user_ids))
            .distinct()
            .all()
        ]
        if assigned_gene_ids or reviewed_assoc_ids:
            records = (
                db.query(GDA)
                .filter(
                    (GDA.gene_id.in_(assigned_gene_ids) if assigned_gene_ids else False)
                    | (GDA.id.in_(reviewed_assoc_ids) if reviewed_assoc_ids else False)
                )
                .all()
            )
            for rec in records:
                if rec.human_reviewer_id in user_ids:
                    rec.human_reviewed_at = None
                    rec.human_reviewer_id = None
                if rec.review_state is not None:
                    rec.review_state = None

        db.query(GdaReview).filter(GdaReview.reviewer_id.in_(user_ids)).delete(
            synchronize_session=False
        )
        db.query(ReviewAssignment).filter(ReviewAssignment.reviewer_id.in_(user_ids)).delete(
            synchronize_session=False
        )
        db.query(GDAEvent).filter(GDAEvent.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.query(User).filter(User.id.in_(user_ids)).delete(synchronize_session=False)
        db.commit()
        print("Cleaned fake dev reviewers, their assignments, reviews, and review states.")


def seed_dev() -> None:
    """Create clearly fake @example.org reviewers and pull one sample batch for cystic."""
    with SessionLocal() as db:
        created_or_existing: list[User] = []
        for spec in FAKE_REVIEWERS:
            user = db.query(User).filter(func.lower(User.email) == spec["email"].lower()).first()
            if user is None:
                user = User(
                    username=spec["username"],
                    email=spec["email"],
                    hashed_password=get_password_hash(DEV_PASSWORD),
                    full_name=spec["full_name"],
                    orcid=spec["orcid"],
                    affiliation=spec["affiliation"],
                    display_consent=spec["display_consent"],
                    clinical_groups=spec["clinical_groups"],
                    role="reviewer",
                    is_active=True,
                    is_verified=True,
                    is_admin=False,
                )
                db.add(user)
                db.flush()
            created_or_existing.append(user)
        db.commit()

        cystic_rev = created_or_existing[0]
        open_cnt = expert_review_service.get_open_count(db, cystic_rev)
        if open_cnt == 0:
            try:
                batch = expert_review_service.pull_next_batch(
                    db, cystic_rev, clinical_group="cyst_cilio"
                )
                print(
                    f"Assigned batch {batch.batch_number} ({batch.assigned_count} genes: "
                    f"{', '.join(batch.gene_symbols)}) to {cystic_rev.username}"
                )
            except Exception as exc:
                print(f"Skipped initial batch pull: {exc}")
        else:
            print(f"{cystic_rev.username} already has {open_cnt} open genes.")

        print(f"Dev fake reviewers ready (password: {DEV_PASSWORD}):")
        for u in created_or_existing:
            print(f"  - {u.username} <{u.email}> groups={u.clinical_groups}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed fake Phase 0 expert reviewers for local dev."
    )
    parser.add_argument("--confirm", action="store_true", help="Confirm local dev execution.")
    parser.add_argument(
        "--clean", action="store_true", help="Remove fake dev reviewers and reset their reviews."
    )
    args = parser.parse_args()
    _guard_env(args.confirm)
    if args.clean:
        clean_dev_seed()
    else:
        seed_dev()


if __name__ == "__main__":
    main()
