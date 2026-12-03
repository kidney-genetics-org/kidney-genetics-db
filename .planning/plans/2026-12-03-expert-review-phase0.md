# Expert Review of AI Curations (Phase 0) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended, with parallel agents for Wave 4) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver Phase 0 of KGDB's expert review workflow so invited domain experts can pull/receive 10-gene review batches, evaluate AI-curated associations with checks + 0–10 score + decision, release records with consent-gated public ORCID credit, and let admins monitor progress and assign batches — with double review explicitly dropped everywhere.

**Architecture:** Extend `users` (`orcid`, `affiliation`, `display_consent`, `clinical_groups`, new role `reviewer`) and `gene_disease_associations` (`review_state`) alongside two new tables (`review_assignments`, `gda_reviews`) in reversible Alembic migration `0031`. Enforce all review, batching, stale-edit (`_require_seen`), SysNDD anti-auto-approval, and privacy rules in a focused `expert_review_service` + PostgreSQL CHECK constraints, exposed under `/api/reviews/*` and `/api/admin/reviews/*` (outside MCP's read-only allowlist). On the Vue 3 frontend, reuse `PageHeader`, `Chip`/`StatusBadge`, `OntologyTerm`, `DataState`, `AdminStatsCard`, `ReviewChip`, and `AssociationProvenance` across `/reviews`, `/curation/associations/:symbol`, and `/admin/review` using OKLCH semantic tokens only.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic (`0031`), PostgreSQL 16 (JSONB + partial unique index + CHECK constraints), Pydantic v2, pytest/httpx; Vue 3, TypeScript, Pinia, Tailwind CSS v4 (OKLCH tokens), shadcn-vue/Reka UI, Vitest.

**Spec:** [.planning/specs/2026-12-03-expert-review-system.md](../specs/2026-12-03-expert-review-system.md) + `/tmp/kgdb-expert-review-2026-12-03/PROMPT.md` + light/dark PNGs in `/tmp/kgdb-expert-review-2026-12-03/design/png/`.

---

## Global Constraints

1. **Branch & first commit:** Work on new branch `feat/expert-review-p0` from `main`; commit `.planning/specs/2026-12-03-expert-review-system.md` as the first commit. Never push, open a PR, or deploy without asking.
2. **Double review dropped everywhere (user override 2026-12-03):** No 20% second-reviewer overlap, no blinded second-reviewer UI note in `/reviews`, no double-review kappa stat card on `/admin/review`. Each gene is assigned to at most one reviewer at a time (`uq_review_assignments_active_gene`).
3. **Phase 0 scope strictly (Ponytail full mode):** Out of scope now — discussion threads, Gene Curator write-back (leave only a single no-op seam `invite_to_gene_curator`), recuration diffs, idle reminders, agreement statistics, contributors page, ORCID in Zenodo/VA-Spec exports, SOP re-check timer, videos. Never edit `../gene-curator`.
4. **Role boundary:** New role `reviewer` may review assigned genes (`/api/reviews/*`) and update own consent/profile (`/api/auth/me`), and MUST receive `403` on all association create/edit/submit/publish/return-to-draft/human-review/workflow endpoints (`require_curator` stays `["admin", "curator"]`).
5. **Server-side & DB rules:** `release` requires `score >= 7`; anything other than `release` (`release_minor_edits`, `do_not_release`, `outside_expertise`) requires a non-empty `comment`; stale-edit guard reuses `_require_seen` (`409`); every state transition writes a `gene_disease_association_events` row (`action` ≤ 20 chars); `do_not_release` sets `review_state = 'under_discussion'` while keeping `status = 'published'` (publicly visible).
6. **SysNDD invariant:** An AI-approved record (`approval_kind = 'ai'`) NEVER becomes human-reviewed except through an explicit reviewer release (or explicit curator `/human-review`). `create`, `update`, `publish`, and `gene_curator_import` MUST NOT set `human_reviewed_at`/`human_reviewer_id`, and `AssociationCreate`/`AssociationUpdate` reject unknown raw fields (`extra="forbid"`).
7. **Privacy:** Review scores, comments, checks, decisions, and `time_spent_seconds` NEVER appear in public endpoints (`GET /api/curation/associations/`), release exports, or MCP. Public records show `human_reviewer_name`, `human_reviewer_orcid`, `human_reviewer_affiliation` ONLY when `reviewer.display_consent` is `True`.
8. **Migrations & seed data:** Migration `0031` must be fully reversible (`upgrade` -> `downgrade` -> `upgrade`), inline check constants (never import from `app.models`), and use `sa.String` + `CheckConstraint` (no PG ENUM). Local dev seed script uses fake `@example.org` reviewers and sandbox ORCIDs ONLY — never read or seed private emails from `/tmp/.../docs/reviewer-roster.md`.
9. **Design system (`DESIGN.md` & `designTokens.spec.ts`):** Tokens only — zero raw Tailwind palette classes (`bg-red-500`, `text-amber-600`, etc.) and zero hex/rgb/hsl literals in components. Identifiers always via `OntologyTerm` (name + MONDO ID). Chips through `Chip`/`StatusBadge`. Loading/empty/error via `DataState`. Lucide icon components via `:icon="Icon"` on `AdminStatsCard` (`adminIcons.spec.ts`). WCAG 2.2 AA in light and dark, `min-h-11` (44 px) on primary action targets.
10. **Shipped labels preserved:** Keep `"AI-reviewed · pending human review"` and `"Human-reviewed"` in `ReviewChip.vue`; add `"In expert review"` (`info`), `"Changes requested"` (`neutral`), and `"Under expert discussion"` (`warning`) via `utils/status.ts`.

---

## Review Focus

Five input classes / failure modes most likely to bite users, each pinned to a specific task's tests:

1. **ORCID ISO 7064 MOD 11-2 checksum & `X` check digit:** A syntactically valid 16-digit ORCID with a wrong check digit (e.g., `0000-0002-1825-009X`) must be rejected (`400`/`422`), while a valid `X` check digit (e.g., `0000-0002-1694-233X`) and standard digit (`0000-0002-1825-0097`) must pass on both invite and volunteer application. *(Pinned in Task 1 & Task 2 tests.)*
2. **Multi-association gene completion & partial decline:** A gene with 2 AI associations stays `state = 'assigned'` (and counted as open) after only 1 association is reviewed; if association 1 is released and association 2 is declined (`outside_expertise`), association 1 stays `Human-reviewed` while only association 2 returns to `review_state = None` in the unassigned pool. *(Pinned in Task 3 tests.)*
3. **Concurrent / stale-record race on review submission:** If `gene_disease_associations.updated_at` changes after a reviewer loads the record (e.g., re-import or concurrent action), submitting any decision with the stale `expected_updated_at` returns `409 Conflict`, writes no `gda_reviews` row, and leaves `review_state` unchanged; the UI displays an inline alert with a reload action. *(Pinned in Task 3 & Task 6 tests.)*
4. **Public credit consent toggle & privacy leak prevention:** When a reviewer with `display_consent = False` releases a record (score 9, private comment), public `GET /api/curation/associations/` and `release_service._curated_by_gene()` return `human_reviewed_at` (so "Human-reviewed" displays) with `human_reviewer_name = human_reviewer_orcid = human_reviewer_affiliation = null`, and zero score/comment/checks/decision keys anywhere; flipping `display_consent = True` immediately exposes name, ORCID, and affiliation. *(Pinned in Task 3 & Task 6 tests.)*
5. **Empty pool, zero-reviewer group, open-batch gate, and decline re-pull exclusion:** Pulling a batch while an open batch exists returns `409`; admin "Assign next batch" on a group with no eligible reviewers or 0 unassigned genes returns `409` with a clear message (never an empty batch); declining a gene prevents the same reviewer from immediately pulling it again while allowing another reviewer in the same group to pull it. *(Pinned in Task 3, Task 5 & Task 7 tests.)*

---

## Parallel Execution Plan

```
Wave 0 (Sequential): Task 0 (branch + spec commit)
Wave 1 (Sequential): Task 1 (Migration 0031, ORCID validator, models, reviewer role, volunteer ORCID copy)
Wave 2 (Sequential): Task 2 (Shared invite helper, schemas, admin invite endpoint + GC seam)
                     Task 3 (Expert review service, API endpoints, TDD rules & privacy tests, SysNDD hardening)
Wave 3 (Sequential): Task 4 (Frontend API client, reviews store, auth store, status.ts, router/SSG, admin dashboard tile)
Wave 4 (PARALLEL — 3 disjoint subagents):
  ├─ Agent A: Task 5 (AppHeader "My reviews" + MyReviews.vue + Profile.vue consent)
  ├─ Agent B: Task 6 (ReviewChip + AssociationProvenance + ReviewPanel.vue + CuratedGene.vue)
  └─ Agent C: Task 7 (AdminReview.vue + Invite Reviewer dialog)
Wave 5 (Sequential): Task 8 (Fake-reviewer dev seed, make check + frontend + MCP checks, live light/dark screenshot comparison)
```

---

### Task 0: Branch Setup and Spec Commit

**Files:**
- Stage & commit existing untracked file: `.planning/specs/2026-12-03-expert-review-system.md`

**Interfaces:**
- Produces: Git branch `feat/expert-review-p0` with `.planning/specs/2026-12-03-expert-review-system.md` committed as the first commit.

- [ ] **Step 1: Verify clean starting state and create branch**

```bash
git status --short
git checkout -b feat/expert-review-p0
```
Expected: Switched to new branch `feat/expert-review-p0` from `main` (`e8fdb9d`).

- [ ] **Step 2: Commit the spec as the first commit**

```bash
git add .planning/specs/2026-12-03-expert-review-system.md
git commit -m "docs(spec): add expert review system design spec"
```
Expected: Single commit on `feat/expert-review-p0`; `git status --short` shows only the plan file if untracked.

---

### Task 1: Migration `0031`, ORCID Checksum Validator, Models, and `reviewer` Role

**Files:**
- Create: `backend/app/core/orcid.py`
- Create: `backend/app/models/expert_review.py`
- Create: `backend/alembic/versions/0031_expert_review_phase0.py`
- Modify: `backend/app/models/user.py:23-81`
- Modify: `backend/app/models/gene_disease_association.py:43-95,176-229`
- Modify: `backend/app/models/__init__.py:1-63`
- Modify: `backend/app/core/dependencies.py:15-55`
- Modify: `backend/app/schemas/auth.py:37-85`
- Modify: `backend/app/schemas/volunteer_application.py:9-30`
- Modify: `backend/app/api/endpoints/auth.py:155-205,580-702`
- Modify: `backend/app/api/endpoints/volunteer_applications.py:170-198`
- Modify: `backend/app/services/gene_curator_import.py:712-724`
- Test: `backend/tests/test_migration_0031_expert_review.py`
- Modify test fixture: `backend/tests/test_volunteer_applications.py:43` (change invalid check-digit ORCID `0000-0002-1825-009X` -> valid sandbox ORCID `0000-0002-1825-0097`)

**Interfaces:**
- Produces:
  - `app.core.orcid.validate_orcid(value: str | None) -> str | None` (ISO 7064 MOD 11-2 checksum; raises `ValueError` on invalid format or check digit).
  - `app.models.expert_review.ReviewAssignment`, `GdaReview`, `ASSIGNMENT_STATES = ("assigned", "completed", "declined")`, `REVIEW_DECISIONS = ("release", "release_minor_edits", "do_not_release", "outside_expertise")`, `REVIEW_CHECK_KEYS = ("entity", "evidence", "classification", "kidney_phenotype", "summary")`.
  - `app.models.gene_disease_association.REVIEW_STATES = ("in_review", "changes_requested", "under_discussion")` and `GeneDiseaseAssociation.review_state`.
  - `app.models.user.User` columns: `orcid`, `affiliation`, `display_consent`, `clinical_groups`.
  - `app.core.dependencies.require_reviewer` (allows `role in ("reviewer", "admin")`).
  - `PATCH /api/auth/me` (`UserProfileUpdate`: `orcid`, `affiliation`, `display_consent` only — never `role`/`email`/`is_active`).

- [ ] **Step 1: Write the failing tests for ORCID checksum, migration `0031`, role boundaries, profile update, and volunteer ORCID copy**

Create `backend/tests/test_migration_0031_expert_review.py`:

```python
"""Migration 0031, ORCID ISO 7064 checksum, reviewer role, and volunteer ORCID copy."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.orcid import validate_orcid
from app.core.security import create_access_token
from app.models.expert_review import GdaReview, ReviewAssignment
from app.models.gene import Gene
from app.models.gene_disease_association import GeneDiseaseAssociation
from app.models.user import User
from app.services import gene_curator_import as gc
from tests.fixtures.auth import get_or_create_user


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


def test_orcid_checksum_accepts_valid_and_x_and_rejects_bad_digit() -> None:
    assert validate_orcid(None) is None
    assert validate_orcid("0000-0002-1825-0097") == "0000-0002-1825-0097"
    assert validate_orcid("0000-0002-1694-233X") == "0000-0002-1694-233X"
    for bad in ("0000-0002-1825-009X", "0000-0002-1825-0098", "not-an-orcid", "0000-0002-1825-009"):
        with pytest.raises(ValueError, match="ORCID"):
            validate_orcid(bad)


@pytest.mark.integration
async def test_reviewer_role_cannot_create_edit_or_publish_associations(
    async_client, db_session
) -> None:
    reviewer = get_or_create_user(
        db_session, "rev_p0_perm", "rev_p0_perm@example.org", "Pw-1!", "reviewer"
    )
    headers = _bearer(reviewer)
    assert (await async_client.get("/api/curation/associations/workflow", headers=headers)).status_code == 403
    assert (
        await async_client.post(
            "/api/curation/associations/",
            json={
                "gene_symbol": "PKD1",
                "disease_id": "MONDO:0004691",
                "disease_name": "ADPKD",
                "evidence_strength": "Definitive",
                "citations": ["PMID:1"],
            },
            headers=headers,
        )
    ).status_code == 403
    for action in ("submit", "publish", "return-to-draft", "human-review"):
        resp = await async_client.post(
            f"/api/curation/associations/999999/{action}",
            json={"expected_updated_at": "2026-01-01T00:00:00+00:00"},
            headers=headers,
        )
        assert resp.status_code == 403, f"reviewer unexpectedly allowed on /{action}"


@pytest.mark.integration
async def test_patch_me_updates_only_consent_affiliation_orcid(async_client, db_session) -> None:
    reviewer = get_or_create_user(
        db_session, "rev_p0_me", "rev_p0_me@example.org", "Pw-1!", "reviewer"
    )
    headers = _bearer(reviewer)
    bad = await async_client.patch(
        "/api/auth/me", json={"orcid": "0000-0002-1825-009X"}, headers=headers
    )
    assert bad.status_code in (400, 422)

    ok = await async_client.patch(
        "/api/auth/me",
        json={
            "display_consent": True,
            "affiliation": "Example University Hospital",
            "orcid": "0000-0002-1825-0097",
        },
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["display_consent"] is True
    assert body["affiliation"] == "Example University Hospital"
    assert body["orcid"] == "0000-0002-1825-0097"
    assert body["role"] == "reviewer"


@pytest.mark.integration
async def test_volunteer_approval_copies_orcid_and_affiliation(async_client, db_session) -> None:
    gene = Gene(approved_symbol="P0VOL1", hgnc_id="HGNC:999031")
    db_session.add(gene)
    db_session.flush()
    admin = get_or_create_user(db_session, "vol_p0_adm", "vol_p0_adm@example.org", "Pw-1!", "admin")
    apply_resp = await async_client.post(
        "/api/volunteer-applications/",
        json={
            "gene_symbol": "P0VOL1",
            "name": "Dr. Fake Volunteer",
            "email": "fake.vol.orcid@example.org",
            "affiliation": "Test Renal Center",
            "orcid": "0000-0002-1825-0097",
            "motivation": "Curating cystic genes.",
        },
    )
    assert apply_resp.status_code == 202
    apps = (await async_client.get("/api/volunteer-applications/", headers=_bearer(admin))).json()["data"]
    app_id = next(a["id"] for a in apps if a["email"] == "fake.vol.orcid@example.org")
    dec = await async_client.post(
        f"/api/volunteer-applications/{app_id}/decision",
        json={"decision": "approved", "role": "curator"},
        headers=_bearer(admin),
    )
    assert dec.status_code == 200, dec.text
    created = db_session.query(User).filter(User.email == "fake.vol.orcid@example.org").one()
    assert created.orcid == "0000-0002-1825-0097"
    assert created.affiliation == "Test Renal Center"


@pytest.mark.integration
def test_db_check_constraints_on_gda_reviews_and_assignments(db_session) -> None:
    gene = Gene(approved_symbol="P0CHK1", hgnc_id="HGNC:999032")
    db_session.add(gene)
    db_session.flush()
    r1 = get_or_create_user(db_session, "chk_r1", "chk_r1@example.org", "Pw-1!", "reviewer")
    r2 = get_or_create_user(db_session, "chk_r2", "chk_r2@example.org", "Pw-1!", "reviewer")
    db_session.execute(
        text(
            "INSERT INTO review_assignments (batch_number, clinical_group, reviewer_id, gene_id, state, due_at)"
            " VALUES (1, 'cyst_cilio', :r1, :g, 'assigned', now() + interval '21 days')"
        ),
        {"r1": r1.id, "g": gene.id},
    )
    db_session.flush()
    # Second simultaneous active assignment on same gene must fail uq_review_assignments_active_gene
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.execute(
                text(
                    "INSERT INTO review_assignments (batch_number, clinical_group, reviewer_id, gene_id, state, due_at)"
                    " VALUES (1, 'cyst_cilio', :r2, :g, 'assigned', now() + interval '21 days')"
                ),
                {"r2": r2.id, "g": gene.id},
            )
    assert ReviewAssignment.__tablename__ == "review_assignments"
    assert GdaReview.__tablename__ == "gda_reviews"
    assert hasattr(GeneDiseaseAssociation, "review_state")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run pytest tests/test_migration_0031_expert_review.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.core.orcid'`).

- [ ] **Step 3: Implement `app/core/orcid.py`, `app/models/expert_review.py`, migration `0031`, and model/auth/volunteer updates**

1. Create `backend/app/core/orcid.py`:
```python
"""ORCID format and ISO 7064 MOD 11-2 checksum validation."""

import re

ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")


def validate_orcid(value: str | None) -> str | None:
    """Validate an ORCID iD string (with ISO 7064 MOD 11-2 check digit)."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not ORCID_RE.match(cleaned):
        raise ValueError("ORCID must match 0000-0000-0000-000X")
    digits = cleaned.replace("-", "")
    total = 0
    for ch in digits[:-1]:
        total = (total + int(ch)) * 2
    remainder = total % 11
    result = (12 - remainder) % 11
    expected = "X" if result == 10 else str(result)
    if digits[-1] != expected:
        raise ValueError("ORCID check digit is invalid")
    return cleaned
```

2. Create `backend/app/models/expert_review.py`:
```python
"""Expert review assignments and per-association review records (Phase 0)."""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func, text

from app.models.base import Base
from app.models.gene_disease_association import CLINICAL_GROUPS

ASSIGNMENT_STATES = ("assigned", "completed", "declined")
REVIEW_DECISIONS = ("release", "release_minor_edits", "do_not_release", "outside_expertise")
REVIEW_CHECK_KEYS = ("entity", "evidence", "classification", "kidney_phenotype", "summary")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ReviewAssignment(Base):
    """One gene assigned to one reviewer within a numbered batch (no double review)."""

    __tablename__ = "review_assignments"
    __table_args__ = (
        Index(
            "uq_review_assignments_active_gene",
            "gene_id",
            unique=True,
            postgresql_where=text("state = 'assigned'"),
        ),
        Index("ix_review_assignments_reviewer_state", "reviewer_id", "state"),
        CheckConstraint(_in("clinical_group", CLINICAL_GROUPS), name="ck_ra_clinical_group"),
        CheckConstraint(_in("state", ASSIGNMENT_STATES), name="ck_ra_state"),
        CheckConstraint("batch_number >= 1", name="ck_ra_batch_number"),
    )

    id = Column(BigInteger, primary_key=True)
    batch_number = Column(Integer, nullable=False)
    clinical_group = Column(String(32), nullable=False)
    reviewer_id = Column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    gene_id = Column(BigInteger, ForeignKey("genes.id"), nullable=False, index=True)
    state = Column(String(20), nullable=False, server_default="assigned")
    assigned_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    due_at = Column(DateTime(timezone=True), nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    reviewer = relationship("User", foreign_keys=[reviewer_id])
    gene = relationship("Gene", foreign_keys=[gene_id])


class GdaReview(Base):
    """One domain expert's private review of a specific AI-curated association version."""

    __tablename__ = "gda_reviews"
    __table_args__ = (
        CheckConstraint(_in("decision", REVIEW_DECISIONS), name="ck_gda_review_decision"),
        CheckConstraint("jsonb_typeof(checks) = 'object'", name="ck_gda_review_checks"),
        CheckConstraint(
            "(decision = 'outside_expertise' AND (score IS NULL OR score BETWEEN 0 AND 10)) "
            "OR (decision <> 'outside_expertise' AND score BETWEEN 0 AND 10)",
            name="ck_gda_review_score",
        ),
        CheckConstraint("decision <> 'release' OR score >= 7", name="ck_gda_review_release_score"),
        CheckConstraint(
            "decision = 'release' OR (comment IS NOT NULL AND length(btrim(comment)) > 0)",
            name="ck_gda_review_comment",
        ),
        CheckConstraint(
            "time_spent_seconds IS NULL OR time_spent_seconds >= 0",
            name="ck_gda_review_time_spent",
        ),
    )

    id = Column(BigInteger, primary_key=True)
    association_id = Column(
        BigInteger, ForeignKey("gene_disease_associations.id"), nullable=False, index=True
    )
    assignment_id = Column(
        BigInteger, ForeignKey("review_assignments.id"), nullable=True, index=True
    )
    reviewer_id = Column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    reviewed_version_at = Column(DateTime(timezone=True), nullable=False)
    reviewed_external_id = Column(String(100), nullable=True)
    checks = Column(JSONB, nullable=False)
    score = Column(Integer, nullable=True)
    decision = Column(String(30), nullable=False)
    comment = Column(Text, nullable=True)
    time_spent_seconds = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    association = relationship("GeneDiseaseAssociation", foreign_keys=[association_id])
    assignment = relationship("ReviewAssignment", foreign_keys=[assignment_id])
    reviewer = relationship("User", foreign_keys=[reviewer_id])
```

3. Create `backend/alembic/versions/0031_expert_review_phase0.py` (inlining all constants, full `upgrade()` and `downgrade()`):
- Adds `users.orcid` (`String(19)`, nullable), `users.affiliation` (`String(300)`, nullable), `users.display_consent` (`Boolean`, not null, `server_default=sa.false()`), `users.clinical_groups` (`JSONB`, nullable) + CHECK `ck_users_clinical_groups` (`clinical_groups IS NULL OR jsonb_typeof(clinical_groups) = 'array'`).
- Adds `gene_disease_associations.review_state` (`String(24)`, nullable) + CHECK `ck_gda_review_state` (`review_state IS NULL OR (approval_kind = 'ai' AND human_reviewed_at IS NULL AND review_state IN ('in_review', 'changes_requested', 'under_discussion'))`).
- Creates `review_assignments` + `uq_review_assignments_active_gene` + `ix_review_assignments_reviewer_state` + check constraints.
- Creates `gda_reviews` + indexes + check constraints.
- `downgrade()` drops `gda_reviews`, drops `review_assignments`, drops `ck_gda_review_state` & `gene_disease_associations.review_state`, drops `ck_users_clinical_groups` & the 4 `users` columns.

4. Update models & dependencies:
- `backend/app/models/user.py`: add `orcid`, `affiliation`, `display_consent`, `clinical_groups` (`JSONB(none_as_null=True)`), and add `"reviewer": ["genes:read", "annotations:read", "reviews:write"]` in `get_permissions()`.
- `backend/app/models/gene_disease_association.py`: add `REVIEW_STATES = ("in_review", "changes_requested", "under_discussion")`, `review_state = Column(String(24), nullable=True)`, and `CheckConstraint("review_state IS NULL OR (approval_kind = 'ai' AND human_reviewed_at IS NULL AND review_state IN ('in_review', 'changes_requested', 'under_discussion'))", name="ck_gda_review_state")`.
- `backend/app/models/__init__.py`: export `GdaReview`, `ReviewAssignment`.
- `backend/app/core/dependencies.py`: add `require_reviewer` allowing `current_user.role in ("reviewer", "admin")`.
- `backend/app/schemas/auth.py`: allow `"reviewer"` in `UserRegister.role` and `UserUpdate.role`; add `orcid`, `affiliation`, `display_consent`, `clinical_groups` to `UserResponse` and `UserUpdate` (validating `orcid` with `validate_orcid` and `clinical_groups` against `CLINICAL_GROUPS`); add `UserProfileUpdate(orcid, affiliation, display_consent)` with `model_config = ConfigDict(extra="forbid")`.
- `backend/app/schemas/volunteer_application.py`: replace regex-only ORCID check with `@field_validator("orcid") -> validate_orcid(v)`; allow `role: Literal["viewer", "curator", "reviewer"] = "curator"`.
- `backend/app/api/endpoints/auth.py`:
  - Update `UserResponse` construction in `/me`, `/users`, `/register`, `/users/{user_id}` to include `orcid`, `affiliation`, `display_consent`, `clinical_groups` (and apply updates to those fields in `PUT /users/{user_id}`).
  - Add `PATCH /api/auth/me` (`UserProfileUpdate`) updating only `orcid`, `affiliation`, `display_consent` on `current_user`.
  - In `delete_user` (`auth.py:675-694`), also check `GeneDiseaseAssociation.human_reviewer_id == user.id`, `GdaReview.reviewer_id == user.id`, and `ReviewAssignment.reviewer_id == user.id` so provenance FKs raise 409 cleanly.
- `backend/app/api/endpoints/volunteer_applications.py`: on approval, copy `application.orcid` and `application.affiliation` to new `User` (and fill missing `orcid`/`affiliation` on existing `User` if currently `None`).
- `backend/app/services/gene_curator_import.py`: in `_replace()`, also reset `record.review_state = None`.
- `backend/tests/test_volunteer_applications.py:43`: fix invalid check-digit fixture `0000-0002-1825-009X` -> `0000-0002-1825-0097`.

- [ ] **Step 4: Apply migration `0031`, verify reversibility, and run tests**

```bash
cd backend && uv run alembic upgrade head
cd backend && uv run alembic downgrade 0030 && uv run alembic upgrade head
cd backend && uv run pytest tests/test_migration_0031_expert_review.py tests/test_volunteer_applications.py -v
```
Expected: Upgrade -> downgrade -> upgrade succeeds cleanly; all tests PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/orcid.py backend/app/models/expert_review.py backend/alembic/versions/0031_expert_review_phase0.py backend/app/models/user.py backend/app/models/gene_disease_association.py backend/app/models/__init__.py backend/app/core/dependencies.py backend/app/schemas/auth.py backend/app/schemas/volunteer_application.py backend/app/api/endpoints/auth.py backend/app/api/endpoints/volunteer_applications.py backend/app/services/gene_curator_import.py backend/tests/test_migration_0031_expert_review.py backend/tests/test_volunteer_applications.py
git commit -m "feat(review): add migration 0031, reviewer role, ORCID checksum, and review models"
```

---

### Task 2: Shared User Invite Helper, Expert Review Schemas, and Admin Invite Endpoint

**Files:**
- Create: `backend/app/services/user_invites.py`
- Create: `backend/app/schemas/expert_review.py`
- Modify: `backend/app/api/endpoints/volunteer_applications.py` (reuse `_unique_username` + `create_invited_user` from `user_invites.py`)
- Create: `backend/app/api/endpoints/expert_reviews.py` (initial router with `POST /api/admin/reviews/invite`, extended in Task 3)
- Modify: `backend/app/main.py` (mount `expert_reviews.admin_router` at `/api/admin/reviews` and `expert_reviews.router` at `/api/reviews`)
- Test: `backend/tests/test_reviewer_invitations.py`

**Interfaces:**
- Consumes: `User`, `validate_orcid`, `CLINICAL_GROUPS`, `notifications.send_transactional`, `email_enabled`, `require_admin`.
- Produces:
  - `app.services.user_invites.create_or_update_invited_user(db, *, email, full_name, role, orcid=None, affiliation=None, clinical_groups=None) -> tuple[User, str | None]`
  - `app.services.user_invites.invite_to_gene_curator(email: str, clinical_groups: list[str]) -> None` (Phase 1 no-op seam)
  - `POST /api/admin/reviews/invite` (`InviteReviewerRequest` -> `InviteReviewerResponse`: `{user_id, email, username, full_name, role, orcid, affiliation, clinical_groups, created, invite_url}`)
  - Full Pydantic schemas in `backend/app/schemas/expert_review.py` consumed by Task 3.

- [ ] **Step 1: Write the failing invitation tests**

Create `backend/tests/test_reviewer_invitations.py`:

```python
"""Admin reviewer invitation flow and Gene Curator Phase 1 seam."""

from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.security import create_access_token
from app.models.user import User
from app.services import user_invites
from tests.fixtures.auth import get_or_create_user


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


@pytest.mark.integration
async def test_admin_invites_new_reviewer_sends_set_password_mail(
    async_client, db_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.org")
    sender = AsyncMock()
    monkeypatch.setattr("app.services.notifications.send_email", sender)
    seam = []
    monkeypatch.setattr(
        user_invites, "invite_to_gene_curator", lambda email, groups: seam.append((email, groups))
    )
    admin = get_or_create_user(db_session, "inv_adm", "inv_adm@example.org", "Pw-1!", "admin")

    resp = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Dr. Fake Cystic",
            "email": "fake.cystic@example.org",
            "orcid": "0000-0002-1825-0097",
            "affiliation": "Example Renal Institute",
            "clinical_groups": ["cyst_cilio"],
        },
        headers=_bearer(admin),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["role"] == "reviewer"
    assert body["orcid"] == "0000-0002-1825-0097"
    assert body["clinical_groups"] == ["cyst_cilio"]
    assert body["created"] is True
    assert body["invite_url"] is None  # hidden when SMTP is enabled
    assert sender.await_count == 1
    assert "/reset-password?token=" in sender.await_args.args[2]
    assert seam == [("fake.cystic@example.org", ["cyst_cilio"])]


@pytest.mark.integration
async def test_invite_returns_url_without_smtp_and_rejects_bad_orcid_and_non_admin(
    async_client, db_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    admin = get_or_create_user(db_session, "inv_adm2", "inv_adm2@example.org", "Pw-1!", "admin")
    curator = get_or_create_user(db_session, "inv_cur", "inv_cur@example.org", "Pw-1!", "curator")

    forbidden = await async_client.post(
        "/api/admin/reviews/invite",
        json={"full_name": "X", "email": "x@example.org", "clinical_groups": ["cakut"]},
        headers=_bearer(curator),
    )
    assert forbidden.status_code == 403

    bad_orcid = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Bad Checksum",
            "email": "bad.orcid@example.org",
            "orcid": "0000-0002-1825-009X",
            "clinical_groups": ["cakut"],
        },
        headers=_bearer(admin),
    )
    assert bad_orcid.status_code in (400, 422)

    ok = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Dr. No Smtp",
            "email": "nosmtp.rev@example.org",
            "orcid": "0000-0002-1694-233X",
            "clinical_groups": ["cakut", "complement"],
        },
        headers=_bearer(admin),
    )
    assert ok.status_code == 201, ok.text
    assert "/reset-password?token=" in (ok.json()["invite_url"] or "")

    # Re-inviting existing reviewer merges clinical_groups without clobbering account
    again = await async_client.post(
        "/api/admin/reviews/invite",
        json={
            "full_name": "Dr. No Smtp",
            "email": "nosmtp.rev@example.org",
            "clinical_groups": ["neoplasia"],
        },
        headers=_bearer(admin),
    )
    assert again.status_code == 201, again.text
    assert again.json()["created"] is False
    assert set(again.json()["clinical_groups"]) == {"cakut", "complement", "neoplasia"}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run pytest tests/test_reviewer_invitations.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.services.user_invites'`).

- [ ] **Step 3: Implement `user_invites.py`, `schemas/expert_review.py`, and invite endpoint**

1. Create `backend/app/services/user_invites.py`:
- Extracts `_unique_username`, `INVITE_VALID_DAYS = 7`, and `create_or_update_invited_user(db, ...)` so `volunteer_applications.py` and `expert_reviews.py` share one password-reset token + account provisioning path.
- Includes explicit Phase 1 seam:
```python
def invite_to_gene_curator(email: str, clinical_groups: list[str]) -> None:
    """Phase 1 seam: send a Gene Curator scope invitation for the same email.

    shortcut: Phase 0 does not call Gene Curator; wire the invitations API call here in Phase 1.
    """
    _ = (email, clinical_groups)
```
2. Update `backend/app/api/endpoints/volunteer_applications.py` to call `user_invites.create_or_update_invited_user`.
3. Create `backend/app/schemas/expert_review.py` containing:
- `InviteReviewerRequest` (`full_name`, `email`, `orcid: str | None`, `affiliation: str | None`, `clinical_groups: list[ClinicalGroupKey]`, min_length=1) & `InviteReviewerResponse`
- `ReviewChecks` (`entity: bool`, `evidence: bool`, `classification: bool`, `kidney_phenotype: bool`, `summary: bool`, `extra="forbid"`)
- `SubmitReviewRequest` (`expected_updated_at: datetime`, `checks: ReviewChecks`, `score: int | None = Field(None, ge=0, le=10)`, `decision: ReviewDecisionType`, `comment: str | None = Field(None, max_length=5000)`, `time_spent_seconds: int | None = Field(None, ge=0, le=86400)`, `extra="forbid"`)
- `SubmittedReviewResponse`, `QueueAssociationItem`, `QueueGeneRow`, `MyQueueResponse`, `GeneReviewContextResponse`, `BatchAssignResponse`, `AdminReviewStats`, `NeedsAttentionItem`, `AdminGroupRow`, `AdminReviewOverviewResponse`.
4. Create `backend/app/api/endpoints/expert_reviews.py` with `router` (`/api/reviews`) and `admin_router` (`/api/admin/reviews`), starting with `POST /invite` (`status_code=201`, `require_admin`), and register both routers in `backend/app/main.py`.

- [ ] **Step 4: Run invitation + volunteer tests**

Run: `cd backend && uv run pytest tests/test_reviewer_invitations.py tests/test_volunteer_applications.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/user_invites.py backend/app/schemas/expert_review.py backend/app/api/endpoints/volunteer_applications.py backend/app/api/endpoints/expert_reviews.py backend/app/main.py backend/tests/test_reviewer_invitations.py
git commit -m "feat(review): add shared invite service, review schemas, and admin reviewer invite endpoint"
```

---

### Task 3: Review Rules, Batch Assignment, Privacy Gate, and SysNDD Hardening (TDD)

**Files:**
- Create: `backend/app/services/expert_review_service.py`
- Modify: `backend/app/api/endpoints/expert_reviews.py` (add reviewer + admin endpoints)
- Modify: `backend/app/schemas/gene_disease_association.py` (`extra="forbid"` on `_Provenance`; add `review_state`, `human_reviewer_orcid`, `human_reviewer_affiliation` to `AssociationResponse`)
- Modify: `backend/app/services/gene_disease_association_service.py` (consent-gate `human_reviewer_name`/`orcid`/`affiliation` in `to_response()`; remove implicit `if record.approval_kind == "ai"` human-review write from `publish()`)
- Modify: `backend/tests/test_gene_curator_import.py:605-656` (set `curator.display_consent = True` in `test_human_review_endpoint`; update `test_human_publishing_an_ai_import_is_its_human_review` to assert that `publish()` does NOT silently set `human_reviewed_at` per SysNDD rule)
- Test (TDD): `backend/tests/test_expert_review_rules.py`
- Test (TDD): `backend/tests/test_expert_review_privacy.py`

**Interfaces:**
- Consumes: `ReviewAssignment`, `GdaReview`, `GeneDiseaseAssociation`, `GeneDiseaseAssociationEvent`, `gene_scores` view, `_require_seen`, `_log`, `_require_reviewer`, `IMPORT_USERNAME`, `require_reviewer`, `require_admin`.
- Produces HTTP API:
  - `GET /api/reviews/my-queue` (`require_reviewer`) -> `MyQueueResponse` (current open or latest batch, progress counts, genes with associations/your scores/statuses, `can_pull_next`)
  - `GET /api/reviews/my-queue/count` (`require_reviewer`) -> `{"open_genes": int}`
  - `POST /api/reviews/batches/pull` (`require_reviewer`) -> `BatchAssignResponse` (pulls next 10 highest-scoring unassigned genes of reviewer's group; `409` if open batch exists or pool empty)
  - `GET /api/reviews/genes/{symbol}` (`require_reviewer`) -> `GeneReviewContextResponse` (returns assignment metadata + reviewer's own past reviews for this gene if assigned, or `{"assigned": false}`)
  - `POST /api/reviews/associations/{association_id}` (`require_reviewer`) -> `SubmittedReviewResponse` (enforces all Step 4 rules)
  - `GET /api/admin/reviews/overview` (`require_admin`) -> `AdminReviewOverviewResponse` (stats cards, `needs_attention` list, per-group table)
  - `POST /api/admin/reviews/groups/{clinical_group}/assign-next-batch` (`require_admin`) -> `BatchAssignResponse` (picks least-loaded eligible reviewer in group, assigns up to 10 highest-scoring genes)

- [ ] **Step 1: Write the failing TDD tests for ALL Step 4 rules and Step 5 privacy**

Create `backend/tests/test_expert_review_rules.py` covering every rule and Review Focus item #2, #3, #5:
1. `test_release_requires_score_at_least_7` — scores 0..6 rejected (`422`), score 7 accepted (`200`), sets `human_reviewed_at`, `human_reviewer_id`, clears `review_state`, writes `review_release` event row.
2. `test_non_release_decisions_require_comment` — empty/whitespace comment rejected (`422`) for `release_minor_edits`, `do_not_release`, `outside_expertise`; valid comment succeeds and sets `review_state = 'changes_requested'` (`review_minor_edits` event), `'under_discussion'` (`review_discuss` event, `status` stays `'published'` and visible on public `GET /api/curation/associations/`), or returns gene to pool (`review_decline` event).
3. `test_stale_updated_at_rejected_with_409_and_writes_nothing` — modifying record `updated_at` before submit returns `409`, leaves `gda_reviews` count unchanged and `review_state` unchanged.
4. `test_batch_takes_10_highest_scoring_genes_with_all_associations_together` — seeds 12 genes with known `gene_scores` (or fallback symbol order) and a multi-association gene (`DNAJB11` with 2 records); pull selects top 10 genes, puts both `DNAJB11` records into `review_state = 'in_review'`, writes `review_assign` events; second pull while open returns `409`.
5. `test_multi_association_gene_completion_and_partial_decline` — reviewing 1 of 2 associations keeps `assignment.state == 'assigned'`; releasing #1 and declining #2 as `outside_expertise` keeps #1 `Human-reviewed` and resets only #2 to `review_state = None`; same reviewer cannot re-pull declined gene, second reviewer in group CAN pull it.
6. `test_admin_assign_next_batch_picks_least_loaded_reviewer_and_handles_empty_group` — assigns to reviewer with fewest open genes; returns `409` when group has no invited reviewers or 0 unassigned genes.
7. `test_unassigned_reviewer_cannot_submit_review` — reviewer not assigned to that gene gets `403`.
8. `test_sysndd_invariant_no_resave_raw_field_or_import_marks_human_reviewed` — `POST /api/curation/associations/` and `PATCH /api/curation/associations/{id}` reject raw `human_reviewed_at` / `human_reviewer_id` / `approval_kind` / `review_state` (`400`/`422`); curator `return-to-draft -> update -> submit -> publish` on an AI record leaves `human_reviewed_at is None`; Gene Curator re-import never sets `human_reviewed_at` and resets `review_state = None`.

Create `backend/tests/test_expert_review_privacy.py` covering Step 5 & Review Focus item #4:
1. `test_public_association_and_release_export_contain_no_score_or_comment` — after both a `release` (score 9, comment `"PRIVATE_RELEASE_NOTE"`) and a `do_not_release` (score 3, comment `"PRIVATE_DISCUSS_NOTE"`), calls anonymous `GET /api/curation/associations/?gene_symbol=...`, anonymous `GET /api/curation/associations/`, and `release_service._curated_by_gene(db_session)` and asserts recursively:
   - None of the forbidden keys `{"score", "review_score", "comment", "review_comment", "checks", "decision", "time_spent_seconds", "reviews"}` appear on any record (note: `scores` on GDA is ClinGen genetic/experimental points, distinct from `score`!).
   - Neither `"PRIVATE_RELEASE_NOTE"` nor `"PRIVATE_DISCUSS_NOTE"` appears anywhere in the serialized JSON string!
2. `test_public_credit_shown_only_when_display_consent_is_true` — with `display_consent = False`, public record has `human_reviewed_at` set, `human_reviewer_name is None`, `human_reviewer_orcid is None`, `human_reviewer_affiliation is None`; after setting `display_consent = True`, all three appear alongside `human_reviewed_at` and `methodology`/`methodology_version`.
3. `test_mcp_allowlist_denies_review_endpoints` — imports or verifies allowlist patterns deny `/api/reviews/my-queue`, `/api/reviews/associations/1`, `/api/admin/reviews/overview`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && uv run pytest tests/test_expert_review_rules.py tests/test_expert_review_privacy.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.services.expert_review_service'`).

- [ ] **Step 3: Implement `expert_review_service.py`, endpoints, privacy gate, and SysNDD hardening**

1. Update `backend/app/schemas/gene_disease_association.py`:
   - Add `model_config = ConfigDict(extra="forbid")` on `_Provenance`.
   - Add `review_state: Literal["in_review", "changes_requested", "under_discussion"] | None = None`, `human_reviewer_orcid: str | None = None`, `human_reviewer_affiliation: str | None = None` to `AssociationResponse`.
2. Update `backend/app/services/gene_disease_association_service.py`:
   - In `to_response(record)`:
     ```python
     reviewer = record.human_reviewer
     if reviewer and reviewer.display_consent:
         data["human_reviewer_name"] = reviewer.full_name or reviewer.username
         data["human_reviewer_orcid"] = reviewer.orcid
         data["human_reviewer_affiliation"] = reviewer.affiliation
     else:
         data["human_reviewer_name"] = None
         data["human_reviewer_orcid"] = None
         data["human_reviewer_affiliation"] = None
     ```
   - In `publish()`: remove lines 363–364 (`if record.approval_kind == "ai": record.human_reviewed_at, ...`).
3. Create `backend/app/services/expert_review_service.py`:
   - `BATCH_SIZE = 10`, `BATCH_DUE_DAYS = 21`.
   - `_select_batch_genes(db, clinical_group, exclude_reviewer_id, limit=BATCH_SIZE)`:
     - Queries distinct `Gene.id` with published AI associations in `clinical_group->>'primary' == clinical_group` where `human_reviewed_at IS NULL` and `review_state IS NULL`.
     - Excludes any `gene_id` with an active `ReviewAssignment(state='assigned')`.
     - Excludes any `gene_id` with `ReviewAssignment(reviewer_id=exclude_reviewer_id, state='declined')`.
     - Left-joins `gene_scores` (`text("gene_scores")` or `table("gene_scores", column("gene_id"), column("percentage_score"))`) and orders by `func.coalesce(gene_scores.c.percentage_score, 0).desc(), Gene.approved_symbol.asc()`, `limit(limit)`.
   - `_assign_batch(db, *, reviewer: User, clinical_group: str, actor: User) -> BatchAssignResponse`:
     - Computes `next_batch = (max batch_number for reviewer) + 1`.
     - Inserts `ReviewAssignment` rows (`due_at = now + timedelta(days=BATCH_DUE_DAYS)`), locks pending AI associations of those genes, sets `review_state = "in_review"`, calls `_log(db, record, "review_assign", actor)` for each, commits (handling `IntegrityError` on `uq_review_assignments_active_gene` with `ResourceConflictError`).
   - `pull_next_batch(db, reviewer: User, clinical_group: str | None)`: rejects with `ResourceConflictError` if reviewer has any `state == "assigned"` assignment; picks requested or first of `reviewer.clinical_groups` that has eligible genes; calls `_assign_batch`.
   - `admin_assign_next_batch(db, clinical_group: str, admin: User)`: validates `clinical_group in CLINICAL_GROUPS`; finds active users with `role in ("reviewer", "curator", "admin")` whose `clinical_groups` JSONB contains `[clinical_group]`; picks user with fewest open (`state == "assigned"`) genes (tie-break by total assignments ASC, `User.id` ASC); calls `_assign_batch`.
   - `submit_review(db, association_id: int, payload: SubmitReviewRequest, reviewer: User)`:
     - Locks association with `_locked(db, association_id)`.
     - Checks `status == "published"`, `approval_kind == "ai"`, `human_reviewed_at is None`.
     - Checks `reviewer.username != IMPORT_USERNAME` and `_require_reviewer(record, reviewer)`.
     - Finds active `ReviewAssignment(gene_id=record.gene_id, reviewer_id=reviewer.id, state="assigned")` with `with_for_update()`; `PermissionDeniedError` if missing.
     - Calls `_require_seen(record, ReviewDecision(expected_updated_at=payload.expected_updated_at))`.
     - Validates rules:
       - `release`: requires `payload.score is not None and payload.score >= 7`.
       - non-`release`: requires `payload.comment and payload.comment.strip()`; for `release_minor_edits`/`do_not_release`, requires `payload.score is not None`.
     - Inserts `GdaReview` row (`reviewed_version_at=record.updated_at`, `reviewed_external_id=record.external_id`, `checks=payload.checks.model_dump()`, `score`, `decision`, `comment`, `time_spent_seconds`).
     - Applies state transition + `_log()`:
       - `release`: `record.human_reviewed_at = now`, `record.human_reviewer_id = reviewer.id`, `record.review_state = None`, `_log(..., "review_release", reviewer)`.
       - `release_minor_edits`: `record.review_state = "changes_requested"`, `_log(..., "review_minor_edits", reviewer)`.
       - `do_not_release`: `record.review_state = "under_discussion"`, `_log(..., "review_discuss", reviewer)`.
       - `outside_expertise`: `assignment.state = "declined"`, `assignment.completed_at = now`; for all `in_review` AI associations of `record.gene_id` (including `record` if still `in_review`), sets `review_state = None` and calls `_log(..., "review_decline", reviewer)`.
     - If decision != `outside_expertise`: checks if any AI association of `record.gene_id` still has `status == "published"`, `human_reviewed_at is None`, `review_state == "in_review"`; if none remain, marks `assignment.state = "completed"`, `assignment.completed_at = now`.
     - Commits and returns `SubmittedReviewResponse`.
   - `get_my_queue(db, reviewer: User)`, `get_open_count(db, reviewer: User)`, `get_gene_context(db, symbol: str, reviewer: User)`, `get_admin_overview(db)`.
4. Wire endpoints in `backend/app/api/endpoints/expert_reviews.py`.
5. Update the two pre-Phase-0 assertions in `backend/tests/test_gene_curator_import.py`.

- [ ] **Step 4: Run all backend curation, review, and privacy tests + ruff**

```bash
cd backend && uv run pytest tests/test_expert_review_rules.py tests/test_expert_review_privacy.py tests/test_gene_curator_import.py tests/test_gene_disease_associations.py tests/test_audit_releases_snapshots.py -v
cd backend && uv run ruff check --no-fix app/ tests/ && uv run ruff format --check app/ tests/
```
Expected: All PASS, zero lint/format issues.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/expert_review_service.py backend/app/api/endpoints/expert_reviews.py backend/app/schemas/gene_disease_association.py backend/app/services/gene_disease_association_service.py backend/tests/test_expert_review_rules.py backend/tests/test_expert_review_privacy.py backend/tests/test_gene_curator_import.py
git commit -m "feat(review): implement review rules, batch assignment, privacy gate, and SysNDD hardening"
```

---

### Task 4: Frontend API Client, Reviews Store, Auth Store, Status Tokens, Router & SSG Config

**Files:**
- Create: `frontend/src/api/reviews.ts`
- Create: `frontend/src/stores/reviews.ts`
- Modify: `frontend/src/types/auth.ts:1-20` (add `reviewer`/`viewer` to `UserRole`; add `full_name`, `orcid`, `affiliation`, `display_consent`, `clinical_groups` to `User`)
- Modify: `frontend/src/stores/auth.ts:41-68,260-381` (add `isReviewer`, `canReview`, and `updateProfile` calling `PATCH /api/auth/me`)
- Modify: `frontend/src/api/curation.ts` (add `review_state`, `human_reviewer_orcid`, `human_reviewer_affiliation` to `Association`)
- Modify: `frontend/src/utils/status.ts:40-78` (add `in_expert_review`, `changes_requested`, `under_expert_discussion`)
- Modify: `frontend/src/router/index.ts:11-21,140-260` (add `requiresReviewer?: boolean`, `/reviews` route, `/admin/review` route)
- Modify: `frontend/src/main.ts:43-62` (enforce `requiresReviewer` -> `authStore.canReview`)
- Modify: `frontend/vite.config.ts:34-47` (exclude `/reviews` from SSG prerendering)
- Modify: `frontend/src/utils/adminIcons.ts` & `frontend/src/views/admin/AdminDashboard.vue` (register `review` tile pointing to `/admin/review`)
- Test: `frontend/src/utils/__tests__/reviewStatus.spec.ts`

**Interfaces:**
- Produces (consumed in parallel by Tasks 5, 6, 7):
  - `frontend/src/api/reviews.ts`: `reviewsApi` (`getMyQueue`, `getOpenCount`, `pullNextBatch`, `getGeneContext`, `submitReview`, `getAdminOverview`, `assignNextBatch`, `inviteReviewer`), plus exact TypeScript types (`ReviewChecks`, `ReviewDecision`, `SubmitReviewInput`, `MyQueueResponse`, `GeneReviewContext`, `AdminReviewOverview`, `InviteReviewerInput`, `InviteReviewerResponse`, `CLINICAL_GROUP_LABELS`, `SCORE_ANCHORS`).
  - `frontend/src/stores/reviews.ts`: `useReviewsStore` (`openCount`, `refreshOpenCount`, `reset`).
  - `useAuthStore`: `isReviewer` (`role === 'reviewer'`), `canReview` (`role === 'reviewer' || isAdmin`), `updateProfile(patch)`.
  - `utils/status.ts`: keys `'in_expert_review'` (`info`, `CircleDot`, `"In expert review"`), `'changes_requested'` (`neutral`, `RotateCcw`, `"Changes requested"`), `'under_expert_discussion'` (`warning`, `MessageSquare`, `"Under expert discussion"`).

- [ ] **Step 1: Write the failing unit test for the new review statuses and score anchors**

Create `frontend/src/utils/__tests__/reviewStatus.spec.ts`:
```ts
import { describe, expect, it } from 'vitest'
import { getStatusConfig } from '@/utils/status'
import { SCORE_ANCHORS } from '@/api/reviews'

describe('expert review status vocabulary', () => {
  it('maps the three Phase 0 review states to exact labels and tones', () => {
    expect(getStatusConfig('in_expert_review')).toMatchObject({
      tone: 'info',
      label: 'In expert review'
    })
    expect(getStatusConfig('changes_requested')).toMatchObject({
      tone: 'neutral',
      label: 'Changes requested'
    })
    expect(getStatusConfig('under_expert_discussion')).toMatchObject({
      tone: 'warning',
      label: 'Under expert discussion'
    })
  })

  it('provides anchor text for every score from 0 to 10', () => {
    expect(SCORE_ANCHORS).toHaveLength(11)
    expect(SCORE_ANCHORS[0]).toBe('Wrong entity, or no kidney association')
    expect(SCORE_ANCHORS[10]).toBe('Fully agree, nothing to change')
  })
})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd frontend && npx vitest run src/utils/__tests__/reviewStatus.spec.ts`
Expected: FAIL (`Cannot find module '@/api/reviews'`).

- [ ] **Step 3: Implement shared frontend foundation files**

- Create `frontend/src/api/reviews.ts` (unwrapped `.data`, matching `src/api/curation.ts`), exporting `SCORE_ANCHORS`, `REVIEW_CHECKS`, `CLINICAL_GROUP_LABELS`, types, and `reviewsApi`.
- Create `frontend/src/stores/reviews.ts` with `openCount: ref<number>(0)`, `refreshOpenCount()` (calls `reviewsApi.getOpenCount()` when `authStore.isReviewer`, catches errors quietly without toast), and `reset()`.
- Update `types/auth.ts`, `stores/auth.ts`, `api/curation.ts`, `utils/status.ts`, `router/index.ts`, `main.ts`, `vite.config.ts`, `utils/adminIcons.ts`, `views/admin/AdminDashboard.vue`.

- [ ] **Step 4: Run Vitest + design token & admin icon checks**

```bash
cd frontend && npx vitest run src/utils/__tests__/reviewStatus.spec.ts src/__tests__/designTokens.spec.ts src/components/admin/__tests__/adminIcons.spec.ts
```
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/api/reviews.ts frontend/src/stores/reviews.ts frontend/src/types/auth.ts frontend/src/stores/auth.ts frontend/src/api/curation.ts frontend/src/utils/status.ts frontend/src/router/index.ts frontend/src/main.ts frontend/vite.config.ts frontend/src/utils/adminIcons.ts frontend/src/views/admin/AdminDashboard.vue frontend/src/utils/__tests__/reviewStatus.spec.ts
git commit -m "feat(review-ui): add reviews API client, store, status vocabulary, and routes"
```

---

### Task 5 (Wave 4 — Parallel Agent A): Header "My reviews", `/reviews` Queue View, and Profile Consent Toggle

**Disjoint write set (no overlap with Tasks 6 & 7):**
- Create: `frontend/src/views/MyReviews.vue`
- Create: `frontend/src/views/__tests__/MyReviews.spec.ts`
- Modify: `frontend/src/layouts/AppHeader.vue`
- Modify: `frontend/src/views/Profile.vue`

**Interfaces:**
- Consumes: `reviewsApi`, `useReviewsStore`, `useAuthStore`, `PageHeader`, `DataState`, `OntologyTerm`, `Chip`, `ReviewChip`, `Button`, `Table`, `Switch`.
- Produces:
  - Header "My reviews" outline button with `ClipboardCheck` icon + info count chip (`openCount`), visible ONLY for `authStore.isReviewer` (and mirrored in mobile drawer).
  - `/reviews` queue page matching `Queue.light.png` & `Queue.dark.png` (without second-reviewer note!).
  - Public credit consent switch (`display_consent`) + ORCID/affiliation display on `/profile`.

- [ ] **Step 1: Write the failing test `frontend/src/views/__tests__/MyReviews.spec.ts`**

Tests:
- Renders `PageHeader` ("My reviews"), batch progress bar (`role="progressbar"` with `aria-valuenow`), gene rows with `OntologyTerm` (name + MONDO ID), AI class `Chip`, your score (`9 · 3` for multi-association gene, `–` when unreviewed), `ReviewChip`, and `Review`/`Open` actions linking to `/curation/associations/:symbol`.
- Shows `"The next batch opens when this one is done"` while open genes remain, and enables `"Pull next batch"` (`min-h-11`) calling `reviewsApi.pullNextBatch()` when current batch is done (or no batch yet).
- Displays `DataState` error state with Retry on API failure (never empty list).
- Header test: `"My reviews"` button with open count renders for `role: 'reviewer'` and does NOT render for `curator`, `viewer`, or anonymous users.

- [ ] **Step 2: Run test to verify it fails**

Run: `cd frontend && npx vitest run src/views/__tests__/MyReviews.spec.ts`
Expected: FAIL (`Cannot find module '@/views/MyReviews.vue'`).

- [ ] **Step 3: Implement `MyReviews.vue`, `AppHeader.vue` update, and `Profile.vue` consent toggle**

- `AppHeader.vue`:
  - Watch `authStore.isReviewer` (immediate) to call `reviewsStore.refreshOpenCount()` or `reviewsStore.reset()`.
  - Desktop right slot: render `<RouterLink to="/reviews">` outline button with `<ClipboardCheck>` + `My reviews` + `<Chip kind="status" status="info" :label="reviewsStore.openCount" />` (using token classes only) when `authStore.isReviewer`.
  - Mobile drawer: mirror `My reviews` link with count when `authStore.isReviewer`.
  - Fix `isActive('/curation/associations')` to match `route.path.startsWith('/curation')`.
- `MyReviews.vue`:
  - Exact layout of `Queue.light.png` / `Queue.dark.png` using `PAGE_CONTAINER`, `PageHeader`, semantic token progress bar (`bg-muted` track + `bg-primary` fill), `DataState`, `Card` + `Table`, `OntologyTerm`, `Chip`, `ReviewChip`, `Button` (first open gene gets `variant="default"`, remaining open genes `variant="outline"`, completed genes `RouterLink` "Open").
  - Zero double-review text anywhere.
  - Footer note + compact inline link to `/profile` if `!authStore.user?.display_consent`.
- `Profile.vue`:
  - Show `ORCID` (linked to `https://orcid.org/{orcid}`, `font-mono`) and `Affiliation` when set.
  - Add `"Reviewer"` to `ROLE_LABELS`.
  - Add a compact `"Public credit"` toggle (`<Switch>` + label `"Show my name, ORCID and affiliation on released records"`) calling `authStore.updateProfile({ display_consent })` with toast confirmation.

- [ ] **Step 4: Run tests and token/a11y checks**

```bash
cd frontend && npx vitest run src/views/__tests__/MyReviews.spec.ts src/__tests__/designTokens.spec.ts src/__tests__/a11yKeyboard.spec.ts
```
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/views/MyReviews.vue frontend/src/views/__tests__/MyReviews.spec.ts frontend/src/layouts/AppHeader.vue frontend/src/views/Profile.vue
git commit -m "feat(review-ui): add My reviews queue page, header badge, and profile consent toggle"
```

---

### Task 6 (Wave 4 — Parallel Agent B): Public Record Credit, `ReviewChip`, `ReviewPanel`, and `CuratedGene` Integration

**Disjoint write set (no overlap with Tasks 5 & 7):**
- Create: `frontend/src/components/curation/ReviewPanel.vue`
- Create: `frontend/src/components/curation/__tests__/ReviewPanel.spec.ts`
- Create: `frontend/src/components/curation/__tests__/ReviewChip.spec.ts`
- Modify: `frontend/src/components/curation/ReviewChip.vue`
- Modify: `frontend/src/components/curation/AssociationProvenance.vue`
- Modify: `frontend/src/components/curation/__tests__/AssociationProvenance.spec.ts`
- Modify: `frontend/src/views/CuratedGene.vue`
- Modify: `frontend/src/views/__tests__/CuratedGene.spec.ts`

**Interfaces:**
- Consumes: `reviewsApi`, `SCORE_ANCHORS`, `REVIEW_CHECKS`, `useReviewsStore`, `useAuthStore`, `Chip`, `Button`, `Checkbox`.
- Produces:
  - `ReviewChip.vue`: handles all 5 review states (`AI-reviewed · pending human review`, `In expert review`, `Changes requested`, `Under expert discussion`, `Human-reviewed`).
  - `AssociationProvenance.vue`: renders `Expert review` `<dt>`/`<dd>` row (`name`, `affiliation`, `ORCID` link, `released YYYY-MM-DD`, SOP version) ONLY when `record.human_reviewed_at && record.human_reviewer_name`.
  - `ReviewPanel.vue`: Props `{ association: Association; existingReview?: ExistingReview | null; associations?: Association[] }`, Emits `{ submitted: [SubmittedReviewResponse]; 'select-association': [number]; reload: [] }`.
  - `CuratedGene.vue`: renders 2-column sticky `ReviewPanel` layout when logged-in reviewer is assigned to this gene, and standard public layout otherwise.

- [ ] **Step 1: Write the failing unit & integration tests**

1. `frontend/src/components/curation/__tests__/ReviewChip.spec.ts`: tests all 5 states (shipped 2 + new 3) and asserts `null` when `approval_kind !== 'ai'`.
2. Update `frontend/src/components/curation/__tests__/AssociationProvenance.spec.ts`: tests that `Expert review` line renders name, affiliation, linked ORCID (`https://orcid.org/...`), release date, and methodology/SOP version when `human_reviewed_at` + `human_reviewer_name` are set, and is omitted when `human_reviewer_name` is `null` (consent withheld).
3. `frontend/src/components/curation/__tests__/ReviewPanel.spec.ts`:
   - Renders 5 checkboxes, 0–10 `role="radiogroup"` (`11` `role="radio"` buttons with `aria-checked`), and live anchor text updating on click/keyboard arrows.
   - `Release` button is primary (`min-h-11`), disabled with reason `"Release (needs 7 or more)"` when score < 7 or unset, enabled at score >= 7.
   - Clicking `Release after minor edits`, `Do not release: discuss`, or `Outside my expertise` without a comment shows inline validation message and does NOT call `reviewsApi.submitReview`.
   - Submitting `Release` with score 9 sends `{ expected_updated_at, checks, score: 9, decision: 'release', comment, time_spent_seconds }`.
   - On `409` stale-record response, renders inline `role="alert"` with a `"Reload record"` button emitting `reload`.
4. Update `frontend/src/views/__tests__/CuratedGene.spec.ts`:
   - Public user: does NOT call `reviewsApi.getGeneContext`, renders standard public view (with `ReviewChip` + `Expert review` provenance line).
   - Assigned reviewer: renders `ReviewPanel`, contextual breadcrumb `Home > My reviews > {symbol}`, and `Back to my reviews` button.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd frontend && npx vitest run src/components/curation/__tests__/ReviewChip.spec.ts src/components/curation/__tests__/ReviewPanel.spec.ts src/components/curation/__tests__/AssociationProvenance.spec.ts src/views/__tests__/CuratedGene.spec.ts`
Expected: FAIL.

- [ ] **Step 3: Implement `ReviewChip.vue`, `AssociationProvenance.vue`, `ReviewPanel.vue`, and `CuratedGene.vue`**

- `ReviewChip.vue`: extend prop `Pick<Association, 'approval_kind' | 'approval_model' | 'human_reviewed_at' | 'human_reviewer_name' | 'review_state'>`. Priority:
  1. `approval_kind !== 'ai'` -> `null`
  2. `human_reviewed_at` -> `status: 'approved'`, `label: 'Human-reviewed'`
  3. `review_state === 'in_review'` -> `status: 'in_expert_review'`
  4. `review_state === 'changes_requested'` -> `status: 'changes_requested'`
  5. `review_state === 'under_discussion'` -> `status: 'under_expert_discussion'`
  6. fallback -> `status: 'warning'`, `label: 'AI-reviewed · pending human review'`
- `AssociationProvenance.vue`: add `Expert review` `<dt>`/`<dd>` row matching `Record.light.png` / `Record.dark.png` (shown only when `record.human_reviewed_at && record.human_reviewer_name`, including affiliation, ORCID link `font-mono`, `released YYYY-MM-DD`, and SOP version if present).
- `ReviewPanel.vue`: match `Review.light.png` / `Review.dark.png` (without Phase 1 Discussion thread card — comment textarea lives cleanly inside the panel), 5 checks, 0–10 `role="radiogroup"` with arrow-key navigation, anchor text, `min-h-11` (44 px) decision buttons, disabled Release below 7 with reason, inline error + 409 reload recovery.
- `CuratedGene.vue`: when `authStore.canReview`, fetch `reviewsApi.getGeneContext(props.symbol)` alongside `curationApi.listPublished`; if `context?.assigned`, render the 2-column sticky `<ReviewPanel>` layout and refresh both the gene records and `reviewsStore.refreshOpenCount()` on `@submitted`.

- [ ] **Step 4: Run tests and token/a11y checks**

```bash
cd frontend && npx vitest run src/components/curation/__tests__/ReviewChip.spec.ts src/components/curation/__tests__/ReviewPanel.spec.ts src/components/curation/__tests__/AssociationProvenance.spec.ts src/views/__tests__/CuratedGene.spec.ts src/__tests__/designTokens.spec.ts src/__tests__/a11yKeyboard.spec.ts
```
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/components/curation/ReviewChip.vue frontend/src/components/curation/AssociationProvenance.vue frontend/src/components/curation/ReviewPanel.vue frontend/src/views/CuratedGene.vue frontend/src/components/curation/__tests__/ReviewChip.spec.ts frontend/src/components/curation/__tests__/ReviewPanel.spec.ts frontend/src/components/curation/__tests__/AssociationProvenance.spec.ts frontend/src/views/__tests__/CuratedGene.spec.ts
git commit -m "feat(review-ui): add review panel, public reviewer credit, and new review states"
```

---

### Task 7 (Wave 4 — Parallel Agent C): `/admin/review` Dashboard and Invite Reviewer Dialog

**Disjoint write set (no overlap with Tasks 5 & 6):**
- Create: `frontend/src/views/admin/AdminReview.vue`
- Create: `frontend/src/views/admin/__tests__/AdminReview.spec.ts`

**Interfaces:**
- Consumes: `reviewsApi`, `CLINICAL_GROUP_LABELS`, `AdminHeader`, `AdminStatsCard`, `DataState`, `OntologyTerm`, `ReviewChip`, `Button`, `Dialog`, `Input`, `Label`, `Checkbox`, `Table`.
- Produces: `/admin/review` admin view matching `Admin.light.png` & `Admin.dark.png` (adapted for no double review: 4th `AdminStatsCard` is `Open batches`, no kappa card, no Phase 1 idle-reminder row).

- [ ] **Step 1: Write the failing test `frontend/src/views/admin/__tests__/AdminReview.spec.ts`**

Tests:
- Renders 4 `AdminStatsCard`s (`Associations`, `Human-reviewed`, `Under discussion`, `Open batches` — NO double-review / kappa card) using Lucide icon components.
- Renders `Needs attention` list with `ReviewChip`, gene symbol, `OntologyTerm` (name + MONDO ID), reviewer score/name, and link to `/curation/associations/:symbol` (plus clean empty message when empty).
- Renders `Groups` table with Group, Reviewers, Records, Genes, Released, Open batches, and `"Assign next batch"` button; clicking `"Assign next batch"` calls `reviewsApi.assignNextBatch(group)` and reloads overview.
- Opens `"Invite reviewer"` `<Dialog>`, validates required fields, submits `reviewsApi.inviteReviewer(...)`, and displays returned `invite_url` when SMTP is disabled.
- Passes `adminIcons.spec.ts`, `adminStatus.spec.ts` (no toast on initial load), and `designTokens.spec.ts`.

- [ ] **Step 2: Run test to verify it fails**

Run: `cd frontend && npx vitest run src/views/admin/__tests__/AdminReview.spec.ts`
Expected: FAIL (`Cannot find module '@/views/admin/AdminReview.vue'`).

- [ ] **Step 3: Implement `frontend/src/views/admin/AdminReview.vue`**

- Uses `PAGE_CONTAINER` + `<AdminHeader title="Expert review" subtitle="Progress per group, open batches and records that need a decision">` with `#actions` button `Invite reviewer`.
- 4 `<AdminStatsCard>` cards (`:icon="Database"`, `:icon="CircleCheck"`, `:icon="MessageSquare"`, `:icon="Layers"`).
- `Needs attention` `<Card>` with `<DataState>` / list of `under_discussion` + `changes_requested` items using `<ReviewChip>` and `<OntologyTerm>`.
- `Groups` `<Card>` with `<Table>` (right-aligned `tabular-nums` counts, disabled `Assign next batch` when `reviewers.length === 0 || unassigned_genes === 0`, inline error alert if API returns 409).
- Footer note matching `Admin.light.png`.
- `<Dialog>` for `Invite reviewer` (full name, email, optional ORCID with format hint, optional affiliation, clinical groups checkboxes, copyable `invite_url` result panel when SMTP disabled).

- [ ] **Step 4: Run tests and admin invariants**

```bash
cd frontend && npx vitest run src/views/admin/__tests__/AdminReview.spec.ts src/components/admin/__tests__/adminIcons.spec.ts src/views/admin/__tests__/adminStatus.spec.ts src/__tests__/designTokens.spec.ts
```
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/views/admin/AdminReview.vue frontend/src/views/admin/__tests__/AdminReview.spec.ts
git commit -m "feat(review-ui): add admin expert review dashboard and invite reviewer dialog"
```

---

### Task 8: Local Dev Fake-Reviewer Seed Script, Full Quality Gates, and Live Light/Dark Visual Comparison

**Files:**
- Create: `backend/scripts/seed_expert_review_dev.py` (dev-only script guarded by `ENVIRONMENT != "production"` + `--confirm`, fake `@example.org` reviewers + valid sandbox ORCIDs only; NEVER touches `/tmp/.../docs/reviewer-roster.md`)

- [ ] **Step 1: Create `backend/scripts/seed_expert_review_dev.py`**

Seeds 2 fake reviewers (`dr.fake.cystic@example.org`, ORCID `0000-0002-1825-0097`, group `cyst_cilio`, `display_consent=True`; `dr.fake.tubulo@example.org`, ORCID `0000-0001-5109-3700`, group `tubulopathy`, `display_consent=False`), assigns batch 1 if none exists, and optionally submits 1 released + 1 under-discussion review on synthetic/dev data so every screen state is visible locally.

- [ ] **Step 2: Run full quality gates across backend, frontend, and MCP**

```bash
make check
cd frontend && npm run lint:check && npm run format:check && npm run test:run && npm run build
make -C mcp check && make -C mcp contract-verify
git diff --check
```
Expected: Every single check passes with zero errors.

- [ ] **Step 3: Start local stack and visually compare all 4 screens in light & dark mode against target PNGs**

- Start `make hybrid-up`, backend (`make backend`), frontend (`make frontend`), run seed script against local dev DB.
- Capture light and dark screenshots of:
  1. `/reviews` vs `/tmp/kgdb-expert-review-2026-12-03/design/png/Queue.{light,dark}.png`
  2. `/curation/associations/<assigned-gene>` vs `Review.{light,dark}.png`
  3. `/curation/associations/<released-gene>` (logged out) vs `Record.{light,dark}.png`
  4. `/admin/review` vs `Admin.{light,dark}.png`
- Inspect every screenshot with `read_file`, verify contrast/alignment/tokens/labels/no-double-review, fix any visual discrepancy before final commit.

- [ ] **Step 4: Commit seed script and any visual polish**

```bash
git add backend/scripts/seed_expert_review_dev.py
git commit -m "chore(review): add local dev fake-reviewer seed script"
```

---

## Key Behavioral Notes for Review

1. **SysNDD hardening on existing `publish()` endpoint:** Previously `gene_disease_association_service.publish()` auto-stamped `human_reviewed_at` when publishing an edited AI import (`test_human_publishing_an_ai_import_is_its_human_review`). Under Phase 0's SysNDD rule ("Never let an AI-approved record become human-reviewed except through an explicit reviewer release"), Task 3 removes that implicit write from `publish()` and updates that test accordingly. Explicit curator `/human-review` remains available for curators/admins; reviewers use `/api/reviews/associations/{id}`.
2. **`display_consent` default (`False`):** New/existing users default to `display_consent = False`, so `to_response()` omits `human_reviewer_name`, `human_reviewer_orcid`, and `human_reviewer_affiliation` until the reviewer opts in (via `/profile` switch or admin update). Existing test `test_human_review_endpoint` will opt its test curator in (`display_consent = True`) and new privacy tests pin both `False` and `True`.
3. **Skipped / Out-of-scope (Ponytail):** No double review (per your instruction), no discussion thread table/UI (Phase 1), no Gene Curator HTTP client (single no-op seam `invite_to_gene_curator`), no "Export reviews" button on `/admin/review` (not in Phase 0 scope), no idle-reminder cron/banner, no contributors page.
