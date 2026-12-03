# Threaded Review Comments & KGDB ↔ Gene Curator Account Federation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans task-by-task. Work across two clean feature branches: `feat/kgdb-federation-comments` in `../gene-curator` and `feat/expert-review-p0` (or follow-up branch) in `kidney-genetics-db`.

**Goal:** Give domain experts threaded, evidence-row-anchored review comments inside KGDB (synced to Gene Curator when configured) and seamless interconnected accounts between KGDB and Gene Curator using open OAuth 2.1 + PKCE / OIDC + ORCID identity standards — with zero external IdP bloat.

**Architecture:** Reuse Gene Curator's existing OAuth 2.1 + PKCE S256 server (`backend/app/mcp/oauth.py`) by adding minimal OIDC claims (`/api/v1/oauth/userinfo`, `/.well-known/openid-configuration`, `openid profile email` scopes) plus email/ORCID-aware scope member provisioning (`POST /api/v1/scopes/{scope_id}/invitations`) and `parent_id` threading on `review_item_comments`. In KGDB, add `gda_review_comments` and `user_identities(provider, subject)` (migration `0033`), a PKCE OAuth client ("Sign in with Gene Curator" / link on `/profile`), an opt-in "Also provision Gene Curator account" checkbox in `/admin/review` & user management, and the anchored Discussion panel on `/curation/associations/:symbol`.

**Standards & Community Evaluation:**
- **Rejected — Dedicated external IdP (Keycloak / Authentik / Zitadel) + RFC 7644 SCIM:** Adds a third runtime, database, and operational surface for ~20 curators across 2 sibling FastAPI apps. Violates Ponytail simplicity.
- **Adopted — OAuth 2.1 + PKCE S256 (RFC 7636/9700) + OIDC UserInfo + Persistent `sub` & ORCID Anchor:** Industry best practice for sibling FastAPI apps without an external IdP. Gene Curator already runs a battle-tested OAuth 2.1 + PKCE S256 server for MCP; exposing `openid profile email` + `/userinfo` makes it a standards-compliant IdP for KGDB in ~100 lines. KGDB anchors linked accounts in `user_identities(provider, subject)` (immutable `sub`, never email alone) with `orcid` as the cross-system researcher identifier (GA4GH / APICURON standard), so adding ORCID OAuth Sign-In later plugs into the exact same table with zero schema changes.

---

## Global Constraints

1. **Privacy invariant preserved:** `gda_review_comments` are strictly internal (authenticated reviewers/curators/admins only). They NEVER appear on public `/api/curation/associations/`, release exports, or MCP.
2. **Existing MCP OAuth untouched:** Adding `openid profile email` scopes and `/api/v1/oauth/userinfo` in `../gene-curator` MUST NOT break existing `read`/`write` MCP OAuth flows or RFC 8414/9728 metadata.
3. **Graceful degradation when unconfigured:** When `GENE_CURATOR_BASE_URL` / credentials are unset (local dev or CI), KGDB's comments, invites, and local login keep working cleanly with clear status feedback.
4. **Upstream `../gene-curator` gates:** All SQL migrations are idempotent numbered files (`database/sql/095_*.sql`), files <= 700 lines, strict `mypy` & `vue-tsc`, `make api-types`, `make test-postgres`, `make diff-cover` >= 90%.
5. **Security:** PKCE S256 mandatory (`state` + `code_verifier` stored in signed HttpOnly cookie), `email` linking only when verified or explicitly confirmed by admin provisioning, no raw secrets committed, `extra="forbid"` on request schemas.

---

## Cross-Repo Task Breakdown

### Part A — Upstream `../gene-curator` (Branch: `feat/kgdb-federation-comments`)

#### Task A1: SQL Migration `095_federation_and_comment_threading.sql` + User ORCID/Institution Exposure
- **Create:** `../gene-curator/database/sql/095_federation_and_comment_threading.sql`
  - Partial unique index `uq_users_orcid_id` on `users(orcid_id) WHERE orcid_id IS NOT NULL`.
  - Add `parent_id UUID REFERENCES review_item_comments(id)` + index on `review_item_comments` (updating immutability trigger so `parent_id` is immutable once set and must belong to the same `curation_id`).
  - Add `password_setup_token_hash CHAR(64)` + `password_setup_expires_at TIMESTAMPTZ` on `users` (nullable) so provisioned accounts can redeem a 7-day set-password link cleanly.
- **Modify:** `../gene-curator/backend/app/models/identity.py`, `backend/app/models/review_comments.py`, `backend/app/schemas/auth.py` (expose `orcid_id`, `institution`, `expertise_areas` in `UserResponse` and `UserUpdate`), `backend/app/schemas/review_comment.py` (add `parent_id`), `backend/app/api/v1/endpoints/review_comments.py` (validate same-curation `parent_id`).
- **Verify:** `make test-postgres` + `make test` + `make api-types`.

#### Task A2: Email/ORCID Scope Invitation & Account Provisioning Endpoint
- **Modify:** `../gene-curator/backend/app/schemas/scope_membership.py`, `backend/app/crud/scope_membership.py`, `backend/app/api/v1/endpoints/scope_memberships.py`
  - Complete `POST /api/v1/scopes/{scope_id}/invitations` so when `user_id` is omitted and `email` (plus optional `name`, `orcid_id`, `institution`) is supplied:
    1. Matches existing user by `orcid_id` (if provided) or lowercase `email`.
    2. If no user exists and `provision_user=True` (admin/scope-admin only), creates an active user with random unusable bcrypt password + 7-day `password_setup_token_hash`, adds the `scope_memberships` invitation (or direct active membership when `auto_accept=True`), and returns `{membership, user_id, created, setup_url}`.
  - Add `POST /api/v1/auth/setup-password` (`{token, new_password}`) redeeming the 7-day setup token cleanly.
- **Test:** `../gene-curator/backend/tests/api/test_scope_invitation_provisioning.py`.

#### Task A3: Minimal OIDC Layer on Existing OAuth 2.1 Server
- **Modify:** `../gene-curator/backend/app/mcp/oauth.py`, `backend/app/api/v1/endpoints/oauth.py`
  - Allow scopes `openid`, `profile`, `email` alongside `read`, `write`.
  - Add `GET /api/v1/oauth/userinfo` (Bearer OAuth token) returning `{sub, email, name, orcid_id, institution, role, scopes: [{scope_id, scope_name, role}]}`.
  - Add `GET /.well-known/openid-configuration` returning standard OIDC discovery JSON pointing to existing `/authorize`, `/token`, `/api/v1/oauth/userinfo`, `code_challenge_methods_supported: ["S256"]`.
- **Test:** `../gene-curator/backend/tests/api/test_oauth_oidc_userinfo.py` (full PKCE S256 flow -> `/userinfo` -> verifies MCP `read`/`write` OAuth still passes).

---

### Part B — Downstream `kidney-genetics-db`

#### Task B1: Migration `0033_review_comments_and_identities.py` + Models + Privacy Tests
- **Create:** `backend/alembic/versions/0033_review_comments_and_identities.py` (reversible)
  - `gda_review_comments(id, association_id FK, parent_id FK nullable, anchor_path VARCHAR(200) nullable, author_id FK, body TEXT, status VARCHAR(20) CHECK IN ('open','resolved'), external_comment_id VARCHAR(100) nullable, created_at, updated_at)`.
  - `user_identities(id, user_id FK, provider VARCHAR(32) CHECK IN ('gene_curator','orcid'), subject VARCHAR(255), email VARCHAR(255), external_metadata JSONB, linked_at, UNIQUE(provider, subject))`.
- **Test (TDD):** `backend/tests/test_review_comments.py` + extend `backend/tests/test_expert_review_privacy.py` proving `gda_review_comments` NEVER leak on public endpoints, exports, or MCP.

#### Task B2: Threaded Anchored Review Comments API + Gene Curator Push Seam
- **Create:** `backend/app/services/gene_curator_client.py` (thin `RetryableHTTPClient` wrapper for optional `GENE_CURATOR_BASE_URL` + service/user token: `provision_scope_member(...)`, `push_review_comment(...)`, `exchange_oauth_code(...)`, `fetch_userinfo(...)`).
- **Modify:** `backend/app/services/expert_review_service.py`, `backend/app/api/endpoints/expert_reviews.py`, `backend/app/schemas/expert_review.py`
  - `GET /api/reviews/associations/{id}/comments` (authenticated reviewers/curators/admins)
  - `POST /api/reviews/associations/{id}/comments` (`{body, anchor_path?, parent_id?}`, optionally syncs to Gene Curator `review-comments` when configured)
  - `PATCH /api/reviews/comments/{comment_id}` (`{body?, status?}`, author edits body, reviewer/curator/admin resolves/reopens).

#### Task B3: Interconnected Accounts — KGDB OAuth 2.1 + PKCE Client & Cross-App Invite/Assign
- **Create:** `backend/app/api/endpoints/oauth_federation.py` (mounted at `/api/auth/oauth`)
  - `GET /api/auth/oauth/providers` (public: returns enabled SSO providers so Login UI only renders `"Sign in with Gene Curator"` when configured!)
  - `GET /api/auth/oauth/gene-curator/start` (generates PKCE S256 verifier + state in signed HttpOnly cookie, redirects to Gene Curator `/authorize`)
  - `GET /api/auth/oauth/gene-curator/callback` (exchanges code, fetches `/userinfo`, links/resolves `user_identities` by `sub` -> `orcid` -> `email`, mints KGDB session + redirects to `/reviews` or `/profile`)
- **Modify:** `backend/app/services/user_invites.py`, `backend/app/api/endpoints/expert_reviews.py`, `backend/app/api/endpoints/auth.py`
  - Wire `invite_to_gene_curator(...)` when `provision_gene_curator=True` on `POST /api/admin/reviews/invite` (and new `POST /api/admin/reviews/users/{user_id}/provision-gene-curator` so admins can link/assign a Gene Curator account to ANY existing KGDB user too!), returning `gene_curator_status` + `gene_curator_setup_url` (when created) and recording `user_identities(provider='gene_curator', subject=gc_user_id)`.

#### Task B4: Frontend UI — Anchored Discussion Card, SSO Button, Profile Link & Admin Provisioning
- **Create:** `frontend/src/components/curation/ReviewCommentsCard.vue` (matching `Review.light.png` / `Review.dark.png`: anchored to evidence rows/sections like `Synopsis`, `Proband P1 (c.101G>A)`, `Points & class`, threaded replies, Resolve/Reopen, token-only WCAG 2.2 AA).
- **Modify:**
  - `frontend/src/views/CuratedGene.vue`: render `<ReviewCommentsCard>` in the left column below the association card for reviewers/curators/admins (with one-click "Comment on row" anchor hook from `AssociationEvidence.vue`!).
  - `frontend/src/views/Login.vue` & `frontend/src/views/Profile.vue`: show `"Sign in with Gene Curator"` when `/api/auth/oauth/providers` reports it enabled; show linked Gene Curator account status on `/profile`.
  - `frontend/src/views/admin/AdminReview.vue` & `frontend/src/views/admin/AdminUserManagement.vue`: add `"Also create / invite Gene Curator account (kidney-genetics scope)"` checkbox in Invite Reviewer dialog (showing Gene Curator setup link if newly provisioned) and `"Assign Gene Curator account"` button for existing KGDB users.
