# Expert review of the AI curations: design proposal

Status: decided 2026-12-03 (see Decisions); ready to implement. Author: Bernt Popp, with Claude.
Context: nine ERA Genes & Kidney board members agreed on 2026-12-01 to review the
AI-precurated genes in their disease category, after ClinGen Kidney raised no
objection. The manuscript (Kidney International) will report this review.

## Recommendation

Build the review into **KGDB**, and keep **Gene Curator** as the place where a
curation is written or rewritten. KGDB already has logins, roles, four-eyes
constraints, an append-only event log, an "AI-approved, pending human review"
flag, volunteer onboarding with ORCID, email and a video pipeline. What it lacks
is the expert layer: a review form with a 0–10 agreement score, comment threads,
batch assignment, a release state that can be withdrawn, and public credit. A
rejected record goes back to Gene Curator for recuration, and the new version is
imported and reviewed again. One review system, one source of curation content.
Reviewers need a KGDB account; whoever recurates also needs a Gene Curator account.

## The workflow, end to end

1. **Invite.** An admin invites a reviewer (name, email, ORCID, clinical group). KGDB
   sends a set-password mail and, through the Gene Curator invitations API, a scope
   invitation with the same email. The reviewer agrees to public credit by name.
2. **Calibrate.** Before the first batch every reviewer scores the same three
   practice records; large spreads are discussed in a short call.
3. **Assign.** The reviewer pulls a batch (10 genes of their group, strongest
   first, all of a gene's records together), or an admin assigns it to the
   reviewer with the fewest open genes. Each gene is reviewed once.
4. **Review.** On the curated-gene page the reviewer ticks five checks, scores
   agreement with the AI record 0–10, and decides: Release, Release after minor
   edits, Do not release (discuss), or Outside my expertise. Anything but Release
   needs a comment. Release needs a score of 7 or more.
5. **Release.** One domain expert's release makes the version "Human-reviewed".
   The public record shows reviewer name, ORCID, affiliation, date and SOP version.
   The score and comments are never public.
6. **Send back.** Minor edits: the maintainer edits in Gene Curator; the new version
   returns to the same reviewer. Do not release: the record is "Under expert
   discussion" (still visible), comments go to Gene Curator, the group's reviewers
   plus Halbritter and Popp agree on a fix, and the gene is recurated (AI rerun
   briefed with the comments, or a human curator). The new version returns to
   review with a "what changed" view.
7. **Reopen.** A reviewer, a public problem report or the ClinGen re-check date
   (2 years Moderate; 3 years Limited, Disputed, Strong) sends a released record
   back to review.
8. **Report.** Admin view: progress per group, open batches, idle reminders (14
   days; batch freed at 21), discussions, score distribution. The
   manuscript reports group-level statistics only.

Designs: canvas https://claude.ai/artifact/8pJcNkp1mimsabGztT1fpt (private to the
owner); local copy with PNGs in `/tmp/kgdb-expert-review-2026-12-03/design/`.

## Where we start (live data, 2026-12-03)

- 716 curated associations on 648 genes, all approved by the AI judge, none yet
  confirmed by a person.
- Classes: 488 *Definitive*, 14 *Strong*, 61 *Moderate*, 109 *Limited*, 28
  *Disputed*, 16 risk-allele classes, 1 *No Known Disease Relationship*.
- Every record carries a clinical group, which matches Jan Halbritter's split:

| Group | Records | Genes | Reviewer(s) proposed on 2026-12-01 |
|---|---:|---:|---|
| cyst_cilio | 137 | 131 | Cornec-Le Gall (AD cystic); Zacchia + Halbritter (AR ciliopathies) |
| tubulopathy | 150 | 131 | Figueres + de Baaij; Olinger (ADTKD) |
| glomerulopathy | 131 | 123 | Simons + Pérez Gómez |
| cakut | 200 | 189 | Chan |
| complement | 26 | 17 | Noris |
| nephrolithiasis | 44 | 41 | Anderegg (added 2026-12-03, consent pending) |
| neoplasia | 27 | 27 | Popp |

## What already exists

| Need | KGDB | Gene Curator | SysNDD (pattern to borrow) |
|---|---|---|---|
| Accounts, roles | JWT, admin/curator/viewer, admin user pages | per-scope roles incl. reviewer | Viewer < Reviewer < Curator < Admin, signup with ORCID, admin approval |
| Onboarding | volunteer application with ORCID → curator account + set-password mail | self-register, then scope invite (no email) | signup → approval → password mail |
| Four-eyes | DB constraints, `_require_seen` stale-edit guard | author/corrector cannot review | author and approver stored separately |
| AI vs human | `approval_kind`, `human_review` endpoint | `ai_then_human` scope policy | assertion state suggested → confirmed (#608) |
| History | append-only event table, no read API | audit log, version numbers, diff | new row per edit, `is_primary` + approved |
| Comments | public problem reports only | flat comments anchored to evidence rows | free-text comment, refusal reason |
| Rating 0–10 | no | no (free JSON only) | no |
| Assignment | no | gene assignment, priority, due date, workload count | batches, gene kept whole, pull next batch |
| Recuration | return-to-draft only | revise = new curation, old stays live | none |
| Credit | reviewer name on record | names in VA-Spec export, no ORCID | static About page |
| Videos | `kidney-genetics-db-educational`, `/tutorials` | user guide | Quarto book + scripted videos |

## Standards this follows

- **ClinGen GDV SOP v12** (2026-02-02): point totals give a provisional class that
  experts may override with a written reason; approved records are frozen and a
  change makes a new version; approval records date, approver and SOP version;
  recuration within 2 years for *Moderate*, 3 years for *Limited*/*Disputed* and
  for *Strong* (from the discovery paper), or on new evidence or a community
  request (Recuration Process v2).
- **PanelApp**: each reviewer's rating and comment is public under their name and
  affiliation, separate from the official status, which only a curator changes.
- **SysNDD**: a reviewer can decline a record as outside their expertise; a gene's
  records stay in one batch; machine content becomes "confirmed" only by an
  explicit human act.
- **Automation bias** (Goddard 2012, PMID 21685142; Dratsch 2023, PMID 37129490):
  reviewers who see the AI answer may agree with it too readily. Not measured with
  a blind call (the points total reveals the class, and most records are
  *Definitive*); a Limitations sentence notes it.
- **Agreement**: expert vs AI only (score distribution, how often the expert changed
  the class). No double review, so no inter-rater statistic (decided 2026-12-03);
  Limitations says so.
- **Credit**: microattribution (Giardine 2011, PMID 21423179), ORCID-linked curator
  credit (APICURON, PMID 33882120), CRediT roles *Data curation* and *Validation*.

No published study has yet had experts review AI-generated gene–disease validity
curations at this scale; the review is itself a result.

## Record states

Each imported Gene Curator version is one reviewable unit. A released version is
frozen; any change produces a new version.

```
AI-curated ──assign──▶ In review ──approve──▶ Released (Freigegeben)
                         │  │                      │
                         │  └─minor edits─▶ Changes requested ─▶ (new version) ─▶ In review
                         │                         │
                         ├─decline─▶ reassigned    │ request re-evaluation / timer
                         │                         ▼
                         └─not released─▶ Under discussion ─▶ Recuration (Gene Curator)
                                                │                 │
                                                │                 └─new version─▶ In review
                                                └─keep / archive / no kidney association
```

- **AI-curated**: public, labelled "AI-curated, awaiting expert review" (today's
  state).
- **Released**: at least one domain expert approved this version and no
  reviewer of it objects. Public badge "Expert-reviewed" with names.
- **Changes requested**: wording, citations or a single evidence row. The
  maintainer (or the AI curator, briefed with the comments) edits in Gene
  Curator; the new version returns to the same reviewer.
- **Under discussion**: a reviewer did not release it, or two reviewers disagree.
  Public label "Under expert discussion"; the record leaves the "expert-reviewed"
  set but stays visible. Participants: both reviewers of the category, Jan
  Halbritter, Bernt Popp. Outcomes: recurate, keep with edits, or archive as
  no primary kidney association.
- **Recuration**: a new Gene Curator curation, either an AI rerun whose brief
  includes the discussion, or a human curation by a reviewer who wants to. The
  old version stays visible, flagged, until the new one is released (Gene
  Curator's own revise model).
- **Reopen**: any released record can be sent back by a reviewer, by a public
  problem report (exists) or by the SOP v12 recuration timer.

## The review form (about 5–10 minutes a record)

1. **Checks**, each "fine" or "issue + comment": entity (gene, MONDO disease,
   inheritance, lumping/splitting), evidence rows and points, final class,
   kidney relevance, summary text.
2. **Agreement 0–10** with the AI record:

| Score | Meaning |
|---:|---|
| 10 | Fully agree, nothing to change |
| 8–9 | Agree; cosmetic or citation edits only |
| 6–7 | Same class; evidence or points need correction |
| 4–5 | Class off by one step, or entity definition questionable |
| 1–3 | Class wrong by two or more steps |
| 0 | Wrong entity, or no kidney association |

3. **Decision**: Release / Release after minor edits / Do not release (discuss) /
   Outside my expertise. Guard rails: release needs a score of 7 or more and the
   same class; a score of 4 or less cannot release.

Stored per review: user, record version seen, score, decision, checks,
comments, time spent. The existing `_require_seen` guard rejects a decision on a
record that changed meanwhile.

## Assignment and workload

- **Unit = gene**: all records of a gene go to the same reviewer (SysNDD #29).
- **Batches of 10 genes**, ordered by evidence score so the top genes come first,
  as Jan proposed. One open batch per reviewer; "next batch" is a button (pull),
  so fast reviewers are not held back and nobody is overloaded.
- **Pools** follow the clinical group; within cyst_cilio the inheritance mode
  separates AD cystic from AR ciliopathies, and ADTKD genes form a named subset of
  tubulopathy.
- **Least-loaded** eligible reviewer gets the next batch when assignment is
  pushed by an admin.
- **Decline** returns genes to the pool with the reason; **inactivity** of 14 days
  sends a reminder, 21 days frees the batch.
- **First round**: 10 genes × 9 reviewers ≈ 90 genes (≈ 100 records, 14% of all),
  a stratified sample the manuscript can report. Nephrolithiasis: Anderegg.
  Neoplasia: Popp.

## Credit

- Users gain `orcid` (checksum-validated), `affiliation` and `display_consent`.
  The volunteer application already collects ORCID; copy it on approval. ORCID
  sign-in can come later.
- Every released record shows "Expert review: name (ORCID), affiliation, date,
  SOP version", next to the AI curator and judge models. The agreement score and
  comments are never public (decided 2026-12-03): they stay in the reviewer and
  admin views, and only group-level statistics appear in the manuscript.
  Names appear only with consent, given at onboarding (PanelApp's condition).
- A **Contributors** page lists reviewers with counts of released, changed and
  discussed records.
- Exports and the public API carry contributions with ORCID and role, without scores (VA-Spec / SEPIO
  "approver" for the human, "assessor" for the AI agent). Zenodo releases list
  reviewers as contributors (role DataCurator); `zenodo_service` already handles
  ORCID.
- The manuscript credits the nine as authors (done in v0.13.0) and reports the
  review in Methods and Limitations.

## Training

- **Reviewer guide** page in KGDB (`/help/review`): the form, the score anchors,
  SOP v12 and lumping/splitting links, what "kidney-related" means in KGDB.
- **Three videos** from the existing `kidney-genetics-db-educational` pipeline
  (Playwright capture, narration, subtitles), recorded on a demo stack with seeded
  reviewer accounts as SysNDD does: (1) getting access and the profile, (2)
  reviewing a record, (3) disagreement and recuration. Scripts go to Jan as DOCX
  with tracked changes before recording.
- **Calibration** before the first batch: every reviewer rates the same three
  records (one clear *Definitive*, one *Limited*, one deliberately flawed). Large
  score spreads are discussed in a 30-minute call.

## Links between KGDB and Gene Curator

Reviews live in KGDB; curation content lives in Gene Curator. Six links, each one API
call (Gene Curator endpoints that exist today are marked *exists*):

1. **Invite to both.** KGDB's "Invite reviewer" also sends a Gene Curator scope
   invitation (`invitations` API, *exists*) with the same email; ORCID links the two
   user records.
2. **Pull versions.** KGDB polls the export feed (`/export/curations?updated_since=`,
   *exists*) hourly; each KGDB record pins the Gene Curator curation version it shows.
   A webhook can replace polling later.
3. **Send back.** "Do not release" or "Release after minor edits" posts the reviewer's
   comments to the curation (`review-comments`, *exists*, anchored to evidence rows)
   with a service token, and either assigns the gene to a recurator
   (`gene_assignments`, *exists*) or starts an AI rerun briefed with the comments
   (`llm-runs`, *exists*).
4. **Show the change.** When the new version arrives, KGDB shows the same reviewer
   what changed, from Gene Curator's row-level diff (`/{curation_id}/diff`, *exists*).
5. **Release back-link.** Gene Curator shows "Released in KGDB" with the reviewer and a
   link, read from KGDB's public API by external ID (new in Gene Curator).
6. **Links both ways.** KGDB records link to Gene Curator (*exists*: "Curated in Gene
   Curator"); Gene Curator curations get "View on kidney-genetics.org" from a URL
   template per scope (new).

Later, one account: Gene Curator already runs an OAuth server for its MCP clients;
KGDB can become an OAuth client so reviewers sign in with their Gene Curator account.

UI vocabulary: reuse the shipped chips (`ReviewChip.vue`: "AI-reviewed · pending
human review", "Human-reviewed"); add "In expert review" (info), "Changes requested"
(neutral) and "Under expert discussion" (warning). The review form is a panel on the
existing curated-gene page (`/curation/associations/:symbol`), not a new page; the
queue is `/reviews`, linked from the header for users with the reviewer role.

## Build plan

**Phase 0, before batches go out (≈1 week)**
- Migration: user `orcid`, `affiliation`, `display_consent`; role `reviewer`
  (may review, may not publish or edit).
- Invitation path: admin invites by email → set-password link (reuse the
  volunteer-approval mail).
- Tables `gda_reviews` and `review_assignments` (batch, user, gene, state, due).
- Review form and "My queue" page; admin batch creation and least-loaded assign.
- Public state badge on records.

**Phase 1 (≈1–2 weeks)**
- `gda_review_comments` with `parent_id` (threads) and a section anchor.
- Release state machine incl. Under discussion and Recuration; the Gene Curator
  bridge (create a revision request with the comments; poll the export with
  `updated_since` for the new version).
- Reminders, a history endpoint over the event table, admin
  dashboard (coverage per group, open batches, score distribution).

**Phase 2**
- Contributors page, ORCID in API/VA-Spec export and Zenodo metadata.
- SOP v12 recuration timer and "request re-evaluation".
- Videos 2 and 3, reviewer guide polish.

Known traps from SysNDD to design out: unsubmitted reviews in approval queues;
edits overwriting the original author; submitting before saving; half-written
saves; accepting raw fields that set approval; AI content turned into "human"
content by a re-save.

## Decisions (Bernt Popp, 2026-12-03)

1. Review in KGDB, recuration in Gene Curator: **yes**. Reviewers get KGDB
   accounts; recurators also need Gene Curator accounts.
2. Records under discussion stay **visible** with a label.
3. **One** domain expert releases a record. No double review (decided after
   discussion: one review per gene, no inter-rater statistic).
4. Blind call: **dropped**.
5. Nephrolithiasis: **Manuel Anderegg** (Charité nephrology; also added as
   manuscript author). Neoplasia: **Bernt Popp**.
6. New **reviewer** role (may review, may not edit or publish): **yes**.
7. Agreement scores and review comments are **not public**.

Answer to the question from Emilie Cornec-Le Gall (2026-12-01): reviewers will be
invited by email to KGDB; no per-gene application is needed.
