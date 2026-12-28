<template>
  <div :class="PAGE_CONTAINER">
    <PageHeader
      title="Reviewer guide"
      description="How domain experts review AI-drafted kidney gene–disease curations, audit lumping and splitting, score agreement, and release records."
    >
      <template #breadcrumb>
        <Breadcrumb>
          <BreadcrumbList>
            <BreadcrumbItem v-for="(crumb, index) in breadcrumbs" :key="index">
              <BreadcrumbLink v-if="!crumb.disabled && crumb.to" as-child>
                <RouterLink :to="crumb.to">{{ crumb.title }}</RouterLink>
              </BreadcrumbLink>
              <BreadcrumbPage v-else>{{ crumb.title }}</BreadcrumbPage>
              <BreadcrumbSeparator v-if="index < breadcrumbs.length - 1" />
            </BreadcrumbItem>
          </BreadcrumbList>
        </Breadcrumb>
      </template>
      <template #actions>
        <Button v-if="canAccessReviews" size="sm" as-child>
          <RouterLink to="/reviews">My reviews</RouterLink>
        </Button>
        <Button v-else-if="!authStore.isAuthenticated" size="sm" as-child>
          <RouterLink to="/login">Sign in</RouterLink>
        </Button>
        <Button v-if="videoManifest" variant="outline" size="sm" as-child>
          <RouterLink to="/tutorials">
            <CirclePlay class="size-4" aria-hidden="true" />
            Video tutorials
          </RouterLink>
        </Button>
      </template>
    </PageHeader>

    <div class="lg:grid lg:grid-cols-[minmax(0,1fr)_13rem] lg:gap-12">
      <div class="min-w-0 space-y-12 leading-relaxed [&_h2]:scroll-mt-20 [&_p]:max-w-[75ch]">
        <section
          id="quick-start"
          aria-labelledby="guide-quick-start"
          class="scroll-mt-20 space-y-4"
        >
          <h2 id="guide-quick-start" class="text-xl font-semibold tracking-tight">
            5-minute quick start
          </h2>
          <ol class="list-decimal space-y-3 pl-5 marker:text-muted-foreground">
            <li>
              <strong class="font-semibold">Sign in to KGDB.</strong> Open the
              <RouterLink to="/login" :class="LINK">sign-in page</RouterLink> with your KGDB
              credentials or click <strong class="font-semibold">Sign in with Gene Curator</strong>
              SSO.
            </li>
            <li>
              <strong class="font-semibold">Add your ORCID and public-credit preference.</strong> On
              your <RouterLink to="/profile" :class="LINK">Profile</RouterLink> page, enter your
              ORCID iD and affiliation and choose whether your name should appear on released
              records.
            </li>
            <li>
              <strong class="font-semibold">Pull a 10-gene batch.</strong> Visit
              <RouterLink to="/reviews" :class="LINK">My reviews</RouterLink>, choose your clinical
              group if you belong to more than one, and pull a batch of 10 unassigned genes.
            </li>
            <li>
              <strong class="font-semibold"
                >Audit Synopsis, Lumping &amp; splitting, and evidence rows.</strong
              >
              Open each assigned gene and check the disease entity, precuration rationale, scored
              genetic and experimental rows, and citations.
            </li>
            <li>
              <strong class="font-semibold">Score 0–10 and submit your decision.</strong> Tick the
              six checklist items, pick an agreement score from 0 to 10, add a comment whenever
              edits or discussion are needed, and submit.
            </li>
          </ol>
        </section>

        <section
          id="decision-matrix"
          aria-labelledby="guide-decisions"
          class="scroll-mt-20 space-y-4"
        >
          <h2 id="guide-decisions" class="text-xl font-semibold tracking-tight">Decision matrix</h2>
          <p class="text-sm text-muted-foreground">
            Each gene–disease association receives one single-reviewer decision. Release is
            immediate at score 7 or higher; every other decision requires a written comment.
          </p>
          <p data-testid="guide-revision" class="text-sm text-muted-foreground">
            <strong class="font-medium text-foreground">You can change a submitted review.</strong>
            Open the gene from
            <RouterLink to="/reviews" class="text-primary underline-offset-4 hover:underline"
              >My reviews</RouterLink
            >
            (genes from other batches are under “Earlier reviews”), select “Change my review”, and
            submit again. The new decision replaces the old one at once: changing a release to
            another decision removes the human-reviewed status and your public credit. Earlier
            versions stay on file. You can no longer change a review once a curator has confirmed
            the record, its content has changed, or the gene is with another reviewer. “Outside my
            expertise” is only available before you submit.
          </p>
          <div class="space-y-3 md:hidden" data-testid="decision-cards">
            <Card
              v-for="row in decisionRows"
              :key="row.key"
              data-testid="decision-card"
              class="gap-2.5 p-4"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="font-semibold text-foreground">{{ row.decision }}</span>
                <Chip
                  v-if="row.badgeStatus"
                  kind="status"
                  :status="row.badgeStatus"
                  :label="row.badgeLabel"
                />
                <Chip v-else kind="neutral" :label="row.badgeLabel" />
              </div>
              <dl class="grid grid-cols-2 gap-2 text-xs">
                <div>
                  <dt class="text-muted-foreground">Agreement score</dt>
                  <dd class="mt-0.5 font-medium text-foreground tabular-nums">
                    {{ row.scoreRequirement }}
                  </dd>
                </div>
                <div>
                  <dt class="text-muted-foreground">Written comment</dt>
                  <dd class="mt-0.5 font-medium text-foreground">{{ row.commentRequirement }}</dd>
                </div>
              </dl>
              <p class="text-sm text-muted-foreground">{{ row.nextStep }}</p>
            </Card>
          </div>

          <Card class="hidden gap-0 overflow-hidden py-0 md:block">
            <Table class="min-w-[44rem]">
              <TableHeader>
                <TableRow class="hover:bg-transparent">
                  <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                    Decision
                  </TableHead>
                  <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                    Agreement score
                  </TableHead>
                  <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                    Written comment
                  </TableHead>
                  <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                    Public badge
                  </TableHead>
                  <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                    What happens next
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                <TableRow v-for="row in decisionRows" :key="row.key" data-testid="decision-row">
                  <TableCell class="px-4 py-3 align-top font-semibold whitespace-nowrap">
                    {{ row.decision }}
                  </TableCell>
                  <TableCell class="px-4 py-3 align-top tabular-nums whitespace-nowrap">
                    {{ row.scoreRequirement }}
                  </TableCell>
                  <TableCell class="px-4 py-3 align-top whitespace-nowrap">
                    {{ row.commentRequirement }}
                  </TableCell>
                  <TableCell class="px-4 py-3 align-top">
                    <Chip
                      v-if="row.badgeStatus"
                      kind="status"
                      :status="row.badgeStatus"
                      :label="row.badgeLabel"
                    />
                    <Chip v-else kind="neutral" :label="row.badgeLabel" />
                  </TableCell>
                  <TableCell class="px-4 py-3 align-top text-sm whitespace-normal">
                    {{ row.nextStep }}
                  </TableCell>
                </TableRow>
              </TableBody>
            </Table>
          </Card>
        </section>

        <section
          id="lumping-splitting"
          aria-labelledby="guide-lumping-splitting"
          class="scroll-mt-20 space-y-4"
        >
          <h2 id="guide-lumping-splitting" class="text-xl font-semibold tracking-tight">
            Lumping &amp; splitting in kidney genetics
          </h2>
          <p>
            Before scoring evidence, curators follow ClinGen Lumping &amp; Splitting guidelines to
            decide whether phenotypes linked to a gene belong under one disease entity (lump) or
            separate entities (split). Check four criteria during every review:
          </p>
          <dl class="grid overflow-hidden rounded-lg border bg-card text-sm sm:grid-cols-2">
            <div
              v-for="criterion in lumpingCriteria"
              :key="criterion.title"
              class="border-t px-4 py-3 first:border-t-0 sm:odd:border-r sm:[&:nth-child(2)]:border-t-0"
            >
              <dt class="font-semibold text-foreground">{{ criterion.title }}</dt>
              <dd class="mt-1 text-muted-foreground">{{ criterion.detail }}</dd>
            </div>
          </dl>

          <div class="space-y-2">
            <h3 class="text-base font-semibold">Nephrology examples</h3>
            <ul class="list-disc space-y-2.5 pl-5 text-sm marker:text-muted-foreground">
              <li>
                <strong class="font-semibold">Split (<span class="font-mono">ABCC6</span>):</strong>
                Generalized arterial calcification of infancy type 2 (GACI2) and pseudoxanthoma
                elasticum (PXE) are curated as distinct disease entities because their clinical
                assertions, presentation, and management diverge.
              </li>
              <li>
                <strong class="font-semibold"
                  >Phenotypic spectrum lumping (<span class="font-mono">HNF1B</span> and
                  <span class="font-mono">TMEM67</span>):</strong
                >{{ ' ' }}<span class="font-mono">HNF1B</span>-related disease spans renal cysts,
                MODY5, and CAKUT; <span class="font-mono">TMEM67</span> spans Meckel, Joubert, and
                COACH ciliopathy phenotypes along one clinical spectrum and is lumped into a single
                entity.
              </li>
              <li>
                <strong class="font-semibold"
                  >Risk-allele susceptibility vs. Mendelian (<span class="font-mono">APOL1</span
                  >):</strong
                >
                High-risk G1/G2 alleles confer susceptibility to focal segmental glomerulosclerosis
                and kidney failure under ClinGen's risk-allele framework rather than a classical
                Mendelian gene–disease assertion.
              </li>
            </ul>
          </div>

          <p class="text-sm text-muted-foreground">
            On an assigned gene page, inspect the
            <strong class="font-medium text-foreground"
              >Lumping &amp; splitting (precuration)</strong
            >
            card inside the evidence panel to verify the decision chip and any replaced MONDO terms.
            Use
            <strong class="font-medium text-foreground"
              >Open precuration
              <ExternalLink class="inline size-3 align-baseline" aria-hidden="true"
            /></strong>
            to inspect the source precuration in Gene Curator, or click the comment icon on the card
            to anchor feedback directly to
            <strong class="font-medium text-foreground">Lumping &amp; splitting</strong> in the
            internal discussion.
          </p>
        </section>

        <section
          id="score-anchors"
          aria-labelledby="guide-score-anchors"
          class="scroll-mt-20 space-y-4"
        >
          <h2 id="guide-score-anchors" class="text-xl font-semibold tracking-tight">
            0–10 agreement score anchors
          </h2>
          <p class="text-sm text-muted-foreground">
            These anchor descriptions match the rating strip in the review panel. Scores 7 to 10
            enable <strong class="font-medium text-foreground">Release</strong>; scores 0 to 6
            require minor edits or curator discussion.
          </p>
          <Card class="gap-0 overflow-hidden py-0">
            <Table>
              <TableHeader>
                <TableRow class="hover:bg-transparent">
                  <TableHead
                    class="w-16 px-3 py-2.5 text-right text-xs font-medium text-muted-foreground sm:w-20 sm:px-4"
                  >
                    Score
                  </TableHead>
                  <TableHead class="px-3 py-2.5 text-xs font-medium text-muted-foreground sm:px-4">
                    Anchor description
                  </TableHead>
                  <TableHead
                    class="px-3 py-2.5 text-xs font-medium whitespace-nowrap text-muted-foreground sm:px-4"
                  >
                    Release eligible
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                <TableRow
                  v-for="row in scoreAnchorRows"
                  :key="row.score"
                  data-testid="score-anchor-row"
                >
                  <TableCell class="px-3 py-2 text-right font-semibold tabular-nums sm:px-4">
                    {{ row.score }}
                  </TableCell>
                  <TableCell class="px-3 py-2 text-sm whitespace-normal sm:px-4">
                    {{ row.anchor }}
                  </TableCell>
                  <TableCell class="px-3 py-2 whitespace-nowrap sm:px-4">
                    <Chip
                      v-if="row.canRelease"
                      kind="status"
                      status="approved"
                      label="Yes (≥ 7)"
                      class="whitespace-nowrap"
                    />
                    <Chip v-else kind="neutral" label="No" class="whitespace-nowrap" />
                  </TableCell>
                </TableRow>
              </TableBody>
            </Table>
          </Card>
        </section>

        <section id="privacy-credit" aria-labelledby="guide-privacy" class="scroll-mt-20 space-y-4">
          <h2 id="guide-privacy" class="text-xl font-semibold tracking-tight">
            Privacy, credit &amp; Gene Curator handoff
          </h2>
          <Card class="gap-3 p-5" data-testid="privacy-summary">
            <div class="flex items-start gap-3">
              <ShieldCheck class="mt-0.5 size-5 shrink-0 text-primary" aria-hidden="true" />
              <div class="min-w-0 space-y-3 text-sm">
                <p>
                  <strong class="font-semibold">Internal review data stays private.</strong>
                  Agreement scores, checklist selections, written review comments, and
                  <strong class="font-semibold">Internal review discussion</strong> threads are
                  <strong class="font-semibold">never</strong> shown publicly on KGDB and are never
                  included in JSON, CSV, or PDF exports.
                </p>
                <p>
                  <strong class="font-semibold">Public credit is opt-in on Release.</strong> Your
                  name, affiliation, and ORCID iD appear on a curated association only after it is
                  released as human-reviewed and only when you enable public credit on your
                  <RouterLink to="/profile" :class="LINK">Profile</RouterLink> page.
                </p>
                <p>
                  <strong class="font-semibold">Deeper edits happen in Gene Curator.</strong> KGDB
                  tracks review decisions and discussion; edits to evidence rows, citations, or
                  precuration lumping and splitting are made in Gene Curator using the direct links
                  on each record.
                </p>
              </div>
            </div>
          </Card>
        </section>

        <section
          v-if="guideVideos.length"
          id="walkthrough-videos"
          aria-labelledby="guide-videos"
          class="scroll-mt-20 space-y-4"
          data-testid="guide-videos"
        >
          <h2 id="guide-videos" class="text-xl font-semibold tracking-tight">Walkthrough videos</h2>
          <ul class="grid gap-3 sm:grid-cols-2">
            <li v-for="video in guideVideos" :key="video.id">
              <RouterLink
                :to="`/tutorials#${video.id}`"
                class="flex h-full flex-col justify-between gap-2 rounded-xl border border-border bg-card p-4 transition-colors hover:bg-muted/50 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              >
                <div class="space-y-1">
                  <div class="flex items-center justify-between gap-2">
                    <span class="font-semibold text-foreground">{{ video.title }}</span>
                    <span class="shrink-0 text-xs text-muted-foreground tabular-nums">
                      {{ formatDuration(video.duration) }}
                    </span>
                  </div>
                  <p class="text-xs text-muted-foreground">{{ video.summary }}</p>
                </div>
                <span class="inline-flex items-center gap-1.5 text-xs font-medium text-primary">
                  <CirclePlay class="size-3.5" aria-hidden="true" />
                  Watch tutorial
                </span>
              </RouterLink>
            </li>
          </ul>
        </section>
      </div>

      <nav aria-label="On this page" class="hidden lg:block">
        <div class="sticky top-20 space-y-3 border-l pl-4 text-sm">
          <p class="font-semibold">On this page</p>
          <ul class="space-y-2">
            <li v-for="item in toc" :key="item.id">
              <a :href="`#${item.id}`" class="text-muted-foreground hover:text-foreground">
                {{ item.label }}
              </a>
            </li>
          </ul>
        </div>
      </nav>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { RouterLink } from 'vue-router'
import { CirclePlay, ExternalLink, ShieldCheck } from 'lucide-vue-next'
import { SCORE_ANCHORS } from '@/api/reviews'
import { formatDuration } from '@/api/videos'
import { Chip, PageHeader, PAGE_CONTAINER } from '@/components/shared'
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator
} from '@/components/ui/breadcrumb'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow
} from '@/components/ui/table'
import { getBreadcrumbSchema, useJsonLd } from '@/composables/useJsonLd'
import { useSeoMeta } from '@/composables/useSeoMeta'
import { loadVideos, useVideos } from '@/composables/useVideos'
import { useAuthStore } from '@/stores/auth'
import { getPublicBreadcrumbsWithParents } from '@/utils/publicBreadcrumbs'

const LINK = 'text-primary underline underline-offset-4 hover:text-primary/80'

const authStore = useAuthStore()
const { manifest: videoManifest } = useVideos()

const canAccessReviews = computed(() =>
  ['reviewer', 'curator', 'admin'].includes(authStore.user?.role ?? '')
)

const breadcrumbs = getPublicBreadcrumbsWithParents([
  { title: 'Curated Associations', to: '/curation/associations' },
  { title: 'Reviewer guide', to: '/curation/guide' }
])

useJsonLd(getBreadcrumbSchema(breadcrumbs))

useSeoMeta({
  title: 'Reviewer guide — Kidney Genetics Database',
  description:
    'Expert review handbook for Kidney-Genetics Database curations: 5-minute quick start, decision matrix, ClinGen lumping & splitting, 0–10 agreement anchors, and privacy rules.',
  canonicalPath: '/curation/guide'
})

interface DecisionRow {
  key: string
  decision: string
  scoreRequirement: string
  commentRequirement: string
  badgeStatus?: string
  badgeLabel: string
  nextStep: string
}

const decisionRows: DecisionRow[] = [
  {
    key: 'release',
    decision: 'Release',
    scoreRequirement: '≥ 7 (required)',
    commentRequirement: 'Optional',
    badgeStatus: 'approved',
    badgeLabel: 'Human-reviewed',
    nextStep:
      'Publishes immediately as human-reviewed. Public credit appears only if you opted in on Profile.'
  },
  {
    key: 'release_minor_edits',
    decision: 'Release after minor edits',
    scoreRequirement: '0–10 (required)',
    commentRequirement: 'Required',
    badgeStatus: 'changes_requested',
    badgeLabel: 'Changes requested',
    nextStep:
      'Remains visible with a Changes requested badge while a curator applies your edits in Gene Curator and re-imports.'
  },
  {
    key: 'do_not_release',
    decision: 'Do not release: discuss',
    scoreRequirement: '0–10 (required)',
    commentRequirement: 'Required',
    badgeStatus: 'under_expert_discussion',
    badgeLabel: 'Under expert discussion',
    nextStep:
      'Holds release and flags the record for curator discussion on classification, evidence, or lumping and splitting.'
  },
  {
    key: 'outside_expertise',
    decision: 'Outside my expertise',
    scoreRequirement: 'Optional',
    commentRequirement: 'Required',
    badgeLabel: 'Unchanged (re-queued)',
    nextStep:
      'Closes your assignment without scoring and returns the gene to the clinical-group pool for another expert.'
  }
]

const lumpingCriteria = [
  {
    title: 'Assertion',
    detail:
      'Decide whether the reported phenotypes represent one unified gene–disease assertion or separate clinical assertions.'
  },
  {
    title: 'Disease entity',
    detail:
      'Check whether MONDO/OMIM terms and clinical features reflect variable expressivity of one condition or distinct diseases.'
  },
  {
    title: 'Molecular mechanism',
    detail:
      'Verify whether variants act through the same mechanism (for example loss of function) or distinct mechanisms (such as loss vs. gain of function).'
  },
  {
    title: 'Mode of inheritance',
    detail:
      'Confirm whether autosomal dominant, recessive, or X-linked presentations justify separate entities or a combined spectrum.'
  }
]

const scoreAnchorRows = SCORE_ANCHORS.map((anchor, score) => ({
  score,
  anchor,
  canRelease: score >= 7
}))

const GUIDE_VIDEO_PAGES = new Set([
  '/curation/guide',
  '/reviews',
  '/curation/associations',
  '/curation/associations/:symbol'
])

const guideVideos = computed(() =>
  (videoManifest.value?.videos ?? []).filter(v => v.pages.some(p => GUIDE_VIDEO_PAGES.has(p)))
)

const toc = computed(() => [
  { id: 'quick-start', label: '5-minute quick start' },
  { id: 'decision-matrix', label: 'Decision matrix' },
  { id: 'lumping-splitting', label: 'Lumping & splitting' },
  { id: 'score-anchors', label: '0–10 score anchors' },
  { id: 'privacy-credit', label: 'Privacy & credit' },
  ...(guideVideos.value.length ? [{ id: 'walkthrough-videos', label: 'Walkthrough videos' }] : [])
])

onMounted(() => {
  void loadVideos()
})
</script>
