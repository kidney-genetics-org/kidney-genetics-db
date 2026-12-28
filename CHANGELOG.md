# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the code follows
[Semantic Versioning](https://semver.org/). Releases before 0.34.0 are described
in the GitHub release notes.

## [0.39.1] - 2026-12-28

Backend and frontend 0.39.1; MCP server 1.0.1.

### Changed

- **Log cleanup**: Debug entries are kept for 7 days, all others for the configured time (30 days by default). When most of the log table is empty space, the daily cleanup gives it back to the disk; before, the table grew to 1.9 GB for 32 MB of logs. The warning about a large log table comes at most once a day. Migration 0039 changes vacuum settings only.

### Fixed

- **Login button**: If the login dialog cannot be loaded, the sign-in page opens; before, nothing happened.

## [0.39.0] - 2026-12-28

Backend and frontend 0.39.0; MCP server 1.0.1.

### Added

- **Resend an invite**: An admin can email an account a new set-password link, valid for 7 days, from User management. It replaces earlier links, and the current password works until the new link is used. The list says who has never signed in.

### Fixed

- **Set-password page**: It no longer says that every link is valid for one hour; an invite link is valid for 7 days.

## [0.38.1] - 2026-12-28

Backend and frontend 0.38.1; MCP server 1.0.1.

### Fixed

- **Reviews of genes with several associations**: Associations with the same disease name are now told apart by type, risk allele and class in the review panel and on My reviews. After a review the page scrolls to the association that the panel shows next, and a changed review stays in view.
- **Changing a submitted review**: A second Enter no longer clears the checks, an unsent change is announced after a reload, Cancel asks before it discards edits, and the form names the verdict in force.
- **My reviews**: Each score is on the line of its association, and earlier reviews have an "Open" link.

## [0.38.0] - 2026-12-28

Backend and frontend 0.38.0; MCP server 1.0.1.

### Added

- **Change a submitted review (#657, #658)**: Reviewers can change their own submitted review until a curator confirms the record, its content changes, or the gene goes to another reviewer. Every version stays on file. My reviews lists genes from other batches under "Earlier reviews".

## [0.37.0] - 2026-12-28

Backend and frontend 0.37.0; MCP server 1.0.1.

### Added

- **Gene & curation-report table export (#559, #656)**: Added single-request `GET /api/genes/export?format=csv|json` (with OWASP CSV formula-injection guarding) plus Export (CSV/JSON) controls on the main gene table (`GeneTable`) and CSV export on `CurationReports`.
- **GeneFoundry MCP federation metadata (#605)**: Added `GET /.well-known/genefoundry.json` (served by both MCP and frontend) and `mcp/server.json` with `data_egress` and publisher ownership declarations.

### Security & Dependencies

- **Full repository audit remediation (#643)**: Hardened auth/session handling (hashed refresh tokens in migration `0036`, lockout concurrency, cross-tab logout, verified-email OAuth linking), atomic backup restore, single-DOI release publish claims (`0037`), review assignment lifecycle (`0038`), evidence uniqueness (`0035`), single-pass `gene_scores` refresh (`0034`), event-loop offloading, bounded caches/logging, and isolated dev vs. prod Compose projects.
- **Dependency & container security (#614, #631, #651, #655)**: Least-privilege GitHub Actions permissions and updated action pins; PostgreSQL base bumped to `17.12-alpine3.24` with `apk upgrade --no-cache` clearing all 88 Trivy alerts; updated backend (`fastapi`, `cachetools`, `filelock`, etc.), frontend (`axios`, `postcss-selector-parser`, `glob`, `cross-spawn`, `terser`, `vue`, `vite`, etc.), and MCP (`fastmcp` 4.2.11) lockfiles.

### Improved

- **Renal neoplasia help copy (#609)**: Clarified in `RenalNeoplasiaChip` and `About` that the renal neoplasia badge is driven strictly by HPO `HP:0009726` (*Renal neoplasm*) annotations.

## [0.36.7] - 2026-12-05

Backend and frontend 0.36.7; MCP server 1.0.1.

### Improved

- **Full-width review table footnotes (`MyReviews`, `AdminReview`)**: Removed the `max-w-[70ch]` and `max-w-[80ch]` caps on the review queue and admin batch footnotes so they align cleanly with the full-width tables above them.

## [0.36.6] - 2026-12-05

Backend and frontend 0.36.6; MCP server 1.0.1.

### Performance & Reliability

- **Zero-flash signed-in header & review strip (`index.html`, `AppHeader`, `auth`, `reviews`)**: Added a pre-paint session/reviews hint script and inline CSS slot reservation so reloading while logged in never flashes the `Login` button or shifts the assigned-reviews strip.
- **Eliminated premature reload `401` cascade (`auth`, `main.ts`)**: Guarded API capability getters (`isAdmin`, `isCurator`, `isReviewer`, `canReview`) on having a live access token, split optimistic display getters (`hasDisplaySession`, `displayCanReview`) for instant UI, started auth refresh before parallel startup imports, and stopped blocking `initReady` on the background `/auth/me` profile sync.
- **Instant SWR review queue & zero-CLS curation pages (`reviews`, `CuratedAssociations`, `CuratedGene`)**: Cached the per-user review queue in `sessionStorage` with stale-while-revalidate refresh, added gene-chip route prefetching, stabilized the `Published associations` card height during loading, decoupled public gene loading from authenticated review context to avoid double-fetching, and matched the 2-column loading skeleton for assigned genes.

## [0.36.5] - 2026-12-05

Backend and frontend 0.36.5; MCP server 1.0.1.

### Performance & Accessibility

- **SSG prerendering for curation pages (`vite.config.ts`)**: Prerendered `/curation/guide` and `/curation/associations` into static HTML for instant first paint and faster mobile LCP.
- **Smaller `/curation/associations` initial bundle (`CuratedAssociations`)**: Lazy-loaded `AssociationForm` via `defineAsyncComponent`, removing `vee-validate` + `zod` (~153 KB raw / 42.6 KB gzipped) from public page loads.
- **Zero-CLS layout stabilization (`Home`, `AppFooter`, `CuratedGene`)**: Locked responsive hero logo height across SSR/hydration, reserved the async video tutorials slot in `AppFooter` and `Home`, and added a fixed-height score placeholder and final-layout loading skeleton on `CuratedGene`.
- **WCAG 2.2 AA touch targets (`AssociationRows`)**: Ensured gene and multi-association pair-header links meet `min-h-6` (`24px`) target sizing.

## [0.36.4] - 2026-12-05

Backend and frontend 0.36.4; MCP server 1.0.1.

### Fixed & Improved

- **Evidence point breakdown (`AssociationEvidence`)**: Fixed parsing of Gene Curator `score_trace` keys (`key`, `items`, `score`, `raw`, `cap`) so section names, row counts, and capped/raw point totals display accurately instead of dashes; dimmed zero-row categories and humanized `review_flags.*` warning prefixes.
- **Scannable probands table & row collapsing (`AssociationEvidence`)**: Replaced the overflowing 14-column probands dump with a compact 4-column clinical layout (`Proband & variant`, `Direction`, `Evidence & citation`, `Points`) and collapsed tables longer than 6 rows to the top 5 with a one-click expand toggle (cutting `WT1` scroll height by ~75% with zero horizontal overflow).
- **Multi-video header & mobile breadcrumb fix (`PageHeader`, `VideoIntro`)**: Wrapped the breadcrumb header row on narrow screens and grouped multi-video routes into a single `Tutorials (n)` dropdown with video titles and durations, eliminating mobile breadcrumb overlap and duplicate `2-min intro` chips.
- **Review workspace polish (`CuratedGene`, `GeneCuratedAssociations`, `ReviewPanel`, `CuratedAssociations`)**: Synced smooth scrolling when switching between associations on multi-entity genes, tightened `ReviewPanel` desktop vertical rhythm, and unified the mobile batch badge on `/curation/associations`.

## [0.36.3] - 2026-12-05

Backend and frontend 0.36.3; MCP server 1.0.1.

### Improved

- **Assigned review task discoverability (`AppHeader`, `UserMenu`, `CuratedAssociations`)**: Surfaced **My reviews** with live open-gene count in the header (desktop and mobile) for admins with active assignments as well as reviewers, added **My Reviews** to the account dropdown, added a compact assigned-genes chip strip at the top of `/curation/associations`, and added inline **Assigned to you** badges on matching published association rows.

## [0.36.2] - 2026-12-05

Backend and frontend 0.36.2; MCP server 1.0.1.

### Added

- **Targeted expert review gene assignment (`POST /api/admin/reviews/assign-genes`)**: Allows admins to assign an explicit, ordered list of unassigned AI-curated genes to a specific reviewer across one or multiple clinical groups, with atomic conflict checks, audit logging, and customizable due window (`due_days`).

## [0.36.1] - 2026-12-04

Backend and frontend 0.36.1; MCP server 1.0.1.

### Fixed & Improved

- **Profile self-service & layout (`/profile`)**: Added a self-service ORCID and institutional affiliation form alongside a balanced 2-column grid layout.
- **ReviewPanel usability**: Added a pinned decision footer, live privacy/public credit preview, draft preservation across edits, and differentiated 6-item vs. 7-item rubric jump anchors.
- **Responsive mobile layouts**: Added responsive mobile card layouts on `/reviews` (`MyReviews`) and `/curation/guide` (`ReviewerGuide`).
- **Multi-association curation polish (`CuratedGene`)**: Synchronized multi-association sort order across views, scoped unique DOM IDs per association, and added a `"Reviewing now"` highlight for the active review target.
- **Evidence, comments & admin review clarity**: Humanized comment row anchor labels (`ReviewCommentsCard`), right-aligned numeric evidence columns (`AssociationEvidence`), and replaced the unstructured needs-attention list in `AdminReview` with a structured ledger.

## [0.36.0] - 2026-12-04

Backend and frontend 0.36.0; MCP server 1.0.1.

### Added

- **Reviewer Handbook (`/curation/guide`)**: Added a dedicated reviewer guide documenting the ClinGen-aligned 6-item review rubric, review outcomes, lumping/splitting checks, and ORCID attribution workflow.
- **ReviewPanel ergonomics & batch flow**: Added a collapsible `? Rubric` drawer, per-check clinical tooltips, a `"Check all 6"` shortcut, quick-comment template chips for common review notes, and a `Next gene in batch` CTA backed by batch navigation metadata.
- **Reviewer onboarding & section navigation**: Added an onboarding strip and ORCID linking prompt on `/reviews` (`MyReviews`), plus section jump navigation across curated gene review cards (`CuratedGene`, `AssociationEvidence`, `ReviewCommentsCard`).

### Changed

- **About page**: Updated `About.vue` to reflect the expert review workflow and link to the Reviewer Handbook.

## [0.35.0] - 2026-12-03

Backend and frontend 0.35.0; MCP server 1.0.1.

### Added

- **Expert review workflow (Phase 0)**: Added single-reviewer gene-disease curation review with `reviewer` role, ISO 7064 ORCID checksum validation, Alembic migration `0031`, shared user invitation flow, batch reviewer assignment, double-review protection, privacy-gated public reviewer attribution with profile opt-in consent, `My reviews` queue with header badge, inline `ReviewPanel` and `ReviewChip` states, and an admin expert review dashboard with reviewer invite dialog.
- **Full Gene Curator evidence & precuration lumping/splitting**: Added Alembic migration `0032` and extended the Gene Curator importer and UI (`AssociationEvidence`, `AssociationProvenance`, `CuratedGene`) to ingest and display full structured evidence rows (genetic/experimental cases, PMIDs, scores, recuration links) and reviewable precuration lumping/splitting decisions.
- **Threaded row-anchored internal review comments**: Added Alembic migration `0033`, threaded review comments API, and `ReviewCommentsCard` UI supporting row-anchored internal discussion threads, thread filtering, and PMID wrapping.
- **Gene Curator OIDC/ORCID federation & dual-account provisioning**: Added federated Gene Curator OAuth/OIDC sign-in, linked external identity management on `Login` and `Profile`, and admin dual-account provisioning across KGDB and Gene Curator in `AdminUserManagement`.

### Changed

- **Curated gene & review UI polish**: Expanded the curation Synopsis to full width with container-aware responsive layout, prevented desktop header overflow with the `My reviews` navigation item, improved SSO reviewer redirect handling and assignment dialog ergonomics, and resolved Lighthouse accessibility findings.

## [0.34.1] - 2026-12-03

Backend and frontend 0.34.1; MCP server 1.0.1.

### Security

- **Backend**: Gated all `/api/admin/cache/*` GET routes and admin/curator stats routes behind `require_admin`/`require_curator`; removed unauthenticated dead `/api/admin/shadow-tests/*` endpoints; fixed `SQLSafeValidator.validate_column()` dot-prefix SQL injection bypass; stopped `/api/auth/refresh` from echoing `HttpOnly` refresh tokens in JSON and added rate limiting; guarded `bcrypt` >72-byte passwords; unified `X-Real-IP` extraction; ordered Starlette middleware so CORS and security headers wrap 429/500 responses.
- **MCP**: Hardened `allowlist.py` and `resolve.py` against path traversal, query/fragment injection, and unvalidated symbols; wired `known_tools` and capped `_tool_buckets` in `RateLimiter` to prevent OOM DoS via bogus tool names.
- **Frontend**: Replaced D3 `.html()` and `innerHTML` sinks across visualizations with DOM construction; escaped JSON-LD `<script>` tags in `useJsonLd.ts` and `generate-gene-pages.ts`; redacted query tokens in client logs and sanitized `Error` objects; reused OWASP CSV escaping across duplicate exporters; hardened redirect validation (`safeRedirectPath`).
- **Containers & Scrapers**: Fixed `backend/Dockerfile` `/usr/local/lib/python3*/ensurepip` removal and removed Chromium `--disable-web-security` from `scrapers/diagnostics/providers/mayo_clinic.py`.

### Fixed

- **Scientific pipelines**: Fixed MouseMine MPO/MGI bulk zygosity via PathQuery `ONE OF`; preserved 5'→3' strand-aware Ensembl GTF exon numbering and skipped `_PAR_Y` overwrites; fixed ClinVar `Pathogenic/Likely pathogenic` counting and labeling; fixed `GET /api/statistics/summary` `single_source_genes` count; preserved `0.0` gene and release scores; made HPO ingestion fail closed on API errors; fixed PubTator 429/5xx retries and hyphenated symbols; fixed PanelApp keyword filtering and pagination; prevented Descartes/Ensembl/HPO dataset outages from looping per-gene fallbacks; fixed `aggregate.py` HPO/panel/literature fields and orphan curation pruning; synced literature scraper HGNC lookups and DOCX/PDF filters.
- **Backend stability & performance**: Offloaded heavy sync DB/CPU/bcrypt/export paths off the single `uvicorn` event loop; fixed `/health` to return HTTP 503 on DB outage without leaking error internals; fixed `CacheService` L2 DataFrame/falsy/`default=str`/`bytes` round-trips and key invalidation; added Alembic migration `0030` indexing `system_logs` and wired `LogMaintenance`; fixed `BackupService` direct `pg_dump`/`pg_restore` and session lifecycles; released `ReleaseService` transactions before Zenodo uploads; bounded `EventBus` queue and fanned out WebSocket broadcasts with timeouts.
- **Frontend & Nginx**: Set nginx HTML `Cache-Control` to `no-cache` with reload-loop cooldown and raised `/api/` proxy timeouts to `180s`; added single-flight 401 refresh and Pinia token sync; fixed WebSocket reconnect lifecycle, NGL/WebGL/mmCIF leaks, virtualized 3D variant list scroll reset, rAF-throttled D3 zoom, `UpSetChart` stale-filter race, `GeneTable` source/`min_count` handling, `NetworkGraph` tab retention, `wildcardMatcher` ReDoS, and admin dialog/pagination resets.
- **MCP & Infra**: Fixed `search_genes` descending `sort="-evidence_score"` and `min_count`/`max_count` validation, closed `ApiClient` on shutdown, fixed sub-1-rps Redis rate limiting, and aligned `docker-compose*.yml`, `Makefile`, and `.github/workflows/cd.yml` (#617).

## [0.34.0] - 2026-11-26

Backend and frontend 0.34.0; MCP server 1.0.0.

### Changed (BREAKING) — MCP server 1.0.0

The MCP server conforms to the Genetics Tool Server specification (GTS v1, Core
level, checked with gts-conformance 0.3.0).

- Tools drop the server's own `kgdb_` prefix; a gateway adds the namespace
  token `kgdb`, so federated names (`kgdb_<tool>`) are unchanged:
  - `kgdb_get_capabilities` → `get_capabilities`
  - `kgdb_resolve_gene` → `resolve_gene`
  - `kgdb_search_genes` → `search_genes`
  - `kgdb_get_gene` → `get_gene`
  - `kgdb_get_gene_evidence` → `get_gene_evidence`
  - `kgdb_get_gene_annotations` → `get_gene_annotations`
  - `kgdb_get_constraint_summary` → `get_constraint_summary`
  - `kgdb_get_interaction_partners` → `get_interaction_partners`
  - `kgdb_get_database_stats` → `get_database_stats`
  - `kgdb_list_sources` → `list_sources`
  - `kgdb_get_release_citation` → `get_release_citation`
  - `kgdb_list_curated_associations` → `list_curated_associations`
- Results use the GeneFoundry response envelope v1.2: the unchanged payload sits
  under `result`, beside `success`, `_meta` (`source`, `data_version`,
  `retrieved_at`, `request_id`, `elapsed_ms`) and `unsafe_for_clinical_use: true`.
- Errors set MCP `isError` and return `success: false`, `error_code`, `message`,
  `retryable`; `error.code` → `error_code`, `allowed` → `allowed_values`, and
  `schema_version`/`is_error` are gone. `temporarily_unavailable` →
  `upstream_unavailable`; the rate limit answers `rate_limited`, an unexpected
  error `internal`. Messages no longer echo the caller's value or an upstream
  error body.
- `serverInfo.name` is `kgdb-mcp` (was `Kidney-Genetics-DB`), and
  `serverInfo.version` is the server's own version (was the framework's).
- `get_gene`, `get_gene_evidence` and `list_curated_associations` convert a
  `gene_symbol` given as an HGNC, Ensembl or `NCBIGene:` id through the resolver
  and echo it in `resolved_from` (they answered `not_found` or ignored the
  filter); a bare number is `invalid_input` naming `resolve_gene`, as it is
  never assigned a namespace silently.
- A `resolve_gene` miss carries `_meta.next_commands` naming `search_genes`.
- Tools publish no `outputSchema`.

### Added — MCP server

- MCP is served at `/mcp`; `/` stays as an alias for existing clients.
- `/health` reports `name`, `version`, `transport` and `path`.
- Required and array parameters carry `examples`.
- `GET /version` joins the read-only allowlist; it supplies `_meta.data_version`.
