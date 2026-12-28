<template>
  <!-- One gene's expert-reviewed associations, without the rest of the gene page -->
  <div :class="PAGE_CONTAINER">
    <PageHeader :title="symbol" :description="pageDescription">
      <template #breadcrumb>
        <Breadcrumb>
          <BreadcrumbList>
            <template v-for="(crumb, index) in breadcrumbs" :key="crumb.title">
              <BreadcrumbItem>
                <BreadcrumbPage v-if="index === breadcrumbs.length - 1">{{
                  crumb.title
                }}</BreadcrumbPage>
                <BreadcrumbLink v-else as-child>
                  <RouterLink :to="crumb.to ?? '/'">{{ crumb.title }}</RouterLink>
                </BreadcrumbLink>
              </BreadcrumbItem>
              <BreadcrumbSeparator v-if="index < breadcrumbs.length - 1" />
            </template>
          </BreadcrumbList>
        </Breadcrumb>
      </template>
      <template #actions>
        <template v-if="isReviewMode">
          <Button variant="outline" size="sm" as-child>
            <RouterLink to="/reviews">Back to my reviews</RouterLink>
          </Button>
          <Button variant="outline" size="sm" as-child>
            <RouterLink to="/curation/guide">
              <BookOpen class="size-4" aria-hidden="true" />
              Reviewer guide
            </RouterLink>
          </Button>
        </template>
        <template v-else>
          <Button
            variant="outline"
            size="sm"
            :aria-label="
              copied === 'link' ? 'Copied link to this page' : 'Share — copy link to this page'
            "
            @click="copy(shareUrl, 'link', 'Link copied')"
          >
            <Check v-if="copied === 'link'" aria-hidden="true" />
            <Share2 v-else aria-hidden="true" />
            <span class="hidden sm:inline">{{ copied === 'link' ? 'Copied' : 'Share' }}</span>
          </Button>
          <DropdownMenu>
            <DropdownMenuTrigger as-child>
              <Button
                variant="outline"
                size="sm"
                :disabled="!records.length"
                aria-label="Export curated associations"
              >
                <Download aria-hidden="true" />
                <span class="hidden sm:inline">Export</span>
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem @click="exportAs('json')">
                <FileJson aria-hidden="true" />
                Export as JSON
              </DropdownMenuItem>
              <DropdownMenuItem @click="exportAs('csv')">
                <FileSpreadsheet aria-hidden="true" />
                Export as CSV
              </DropdownMenuItem>
              <DropdownMenuItem @click="printPdf(`${symbol}-curated-associations-${today()}`)">
                <FileText aria-hidden="true" />
                Export as PDF
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          <VolunteerDialog :symbol="symbol" />
          <ReportCurationDialog :symbol="symbol" />
        </template>
        <Button variant="outline" size="sm" as-child>
          <RouterLink :to="`/genes/${symbol}`">Evidence and gene page</RouterLink>
        </Button>
      </template>
    </PageHeader>

    <!-- The automated score is a separate layer: curations never feed it -->
    <p
      class="mb-4 flex min-h-6 flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground"
      data-testid="kgdb-score"
    >
      <template v-if="gene?.evidence_score != null">
        <span>KGDB evidence score</span>
        <span class="font-medium text-foreground tabular-nums">{{
          Math.round(gene.evidence_score * 10) / 10
        }}</span>
        <Chip v-if="gene.evidence_tier" :tier="gene.evidence_tier" />
        <span>· not changed by these curations ·</span>
      </template>
      <span
        v-else-if="loading"
        aria-hidden="true"
        class="inline-block h-5 w-96 max-w-full rounded-md bg-muted motion-safe:animate-pulse"
      />
      <RouterLink to="/about#scoring" :class="LINK">How the score works</RouterLink>
      <span aria-hidden="true">·</span>
      <RouterLink to="/about#curation" :class="LINK">How expert classifications work</RouterLink>
    </p>

    <section
      v-for="item in withdrawn"
      :key="item.id"
      ref="withdrawnRef"
      tabindex="-1"
      :aria-label="`${item.disease_name} was withdrawn`"
      data-testid="withdrawn-notice"
      class="mb-4 space-y-2 rounded-md border border-warning/40 bg-warning-subtle px-3 py-2 text-sm text-warning outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <p>
        {{ item.disease_name }} ({{ item.disease_id }}) was withdrawn and can no longer be reviewed.
        <template v-if="unsentTexts(item.id).length">
          Your unsent text is below. Copy what you want to keep.
        </template>
      </p>
      <p
        v-for="(text, index) in unsentTexts(item.id)"
        :key="index"
        class="whitespace-pre-line text-foreground [overflow-wrap:anywhere]"
      >
        {{ text }}
      </p>
      <Button type="button" variant="outline" size="sm" @click="dismissWithdrawn(item.id)">
        {{ unsentTexts(item.id).length ? 'Discard text' : 'Dismiss' }}
      </Button>
    </section>

    <DataState
      :loading="pageLoading"
      :error="error"
      error-title="Could not load the associations"
      :empty="!records.length && !noAssociation"
      :empty-message="`No published expert-reviewed associations for ${symbol}.`"
      min-height="24rem"
      @retry="load"
    >
      <template #loading>
        <div
          v-if="expectReviewMode"
          class="grid grid-cols-1 items-start gap-6 lg:grid-cols-[minmax(0,1fr)_360px]"
        >
          <div class="space-y-4">
            <div class="h-10 rounded-lg border border-border bg-card" />
            <div class="space-y-4 rounded-xl border border-border bg-card p-6">
              <div class="h-5 w-48 rounded-md bg-muted motion-safe:animate-pulse" />
              <div class="space-y-2">
                <div class="h-4 w-full rounded-md bg-muted motion-safe:animate-pulse" />
                <div class="h-4 w-5/6 rounded-md bg-muted motion-safe:animate-pulse" />
                <div class="h-4 w-2/3 rounded-md bg-muted motion-safe:animate-pulse" />
              </div>
              <div class="grid grid-cols-2 gap-3 pt-2 sm:grid-cols-4">
                <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
                <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
                <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
                <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
              </div>
            </div>
          </div>
          <div class="space-y-3 rounded-xl border border-border bg-card p-4">
            <div class="h-5 w-28 rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="space-y-2 pt-1">
              <div class="h-4 w-full rounded-md bg-muted motion-safe:animate-pulse" />
              <div class="h-4 w-5/6 rounded-md bg-muted motion-safe:animate-pulse" />
              <div class="h-4 w-4/5 rounded-md bg-muted motion-safe:animate-pulse" />
              <div class="h-4 w-full rounded-md bg-muted motion-safe:animate-pulse" />
            </div>
            <div class="h-9 w-full rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="h-10 w-full rounded-md bg-muted motion-safe:animate-pulse" />
          </div>
        </div>
        <div v-else class="space-y-4 rounded-xl border border-border bg-card p-6">
          <div class="h-5 w-48 rounded-md bg-muted motion-safe:animate-pulse" />
          <div class="space-y-2">
            <div class="h-4 w-full rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="h-4 w-5/6 rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="h-4 w-2/3 rounded-md bg-muted motion-safe:animate-pulse" />
          </div>
          <div class="grid grid-cols-2 gap-3 pt-2 sm:grid-cols-4">
            <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
            <div class="h-10 rounded-md bg-muted motion-safe:animate-pulse" />
          </div>
        </div>
      </template>
      <div
        v-if="isReviewMode && activeAssociation"
        class="grid grid-cols-1 items-start gap-6 lg:grid-cols-[minmax(0,1fr)_360px]"
      >
        <div class="space-y-6">
          <nav
            aria-label="Jump to review section"
            class="flex flex-wrap items-center gap-1.5 rounded-lg border border-border bg-card px-3 py-2 text-xs"
          >
            <span class="mr-1 font-medium text-muted-foreground">Jump to:</span>
            <a
              :href="`#gda-${activeAssociation.id}`"
              class="rounded-md px-2 py-1 font-medium text-foreground transition-colors hover:bg-muted hover:text-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              Synopsis
            </a>
            <a
              v-if="hasActiveEvidenceData"
              :href="`#lumping-splitting-${activeAssociation.id}`"
              class="rounded-md px-2 py-1 font-medium text-foreground transition-colors hover:bg-muted hover:text-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              Lumping &amp; splitting
            </a>
            <a
              :href="`#evidence-rows-${activeAssociation.id}`"
              class="rounded-md px-2 py-1 font-medium text-foreground transition-colors hover:bg-muted hover:text-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              Evidence rows
            </a>
            <a
              v-if="canComment"
              href="#internal-discussion"
              class="rounded-md px-2 py-1 font-medium text-foreground transition-colors hover:bg-muted hover:text-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              Internal discussion
            </a>
            <a
              href="#review-panel"
              class="rounded-md px-2 py-1 font-medium text-primary transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none lg:hidden"
            >
              Your review
            </a>
          </nav>
          <GeneCuratedAssociations
            :records="sortedRecords"
            :active-association-id="
              sortedRecords.length > 1 ? (activeAssociation?.id ?? null) : null
            "
            :no-association="noAssociation"
            :commentable="canComment"
            standalone
            expand-evidence
            @select-association="selectAssociation"
            @anchor-comment="(assocId, path) => handleAnchorComment(assocId, path)"
          />
          <div
            v-if="canComment && activeAssociation"
            id="internal-discussion"
            ref="commentsCardRef"
            class="scroll-mt-24"
          >
            <ReviewCommentsCard
              :association-id="activeAssociation.id"
              :association-label="commentsAssociationLabel"
              :selected-anchor="selectedAnchor"
              :reload-key="commentsReloadKey"
              @clear-anchor="selectedAnchor = null"
            />
          </div>
        </div>
        <ReviewPanel
          id="review-panel"
          class="scroll-mt-24"
          :association="activeAssociation"
          :associations="sortedRecords"
          :existing-review="reviewContext?.reviews_by_association[activeAssociation.id] ?? null"
          :assignment-state="reviewContext?.assignment_state ?? null"
          :batch-position="reviewContext?.batch_position ?? null"
          :batch-total="reviewContext?.batch_total ?? null"
          :next-gene-symbol="reviewContext?.next_gene_symbol ?? null"
          @select-association="selectAssociation"
          @submitted="onReviewSubmitted"
          @reload="reloadRecord"
        />
      </div>
      <div v-else class="space-y-6">
        <GeneCuratedAssociations
          :records="sortedRecords"
          :no-association="noAssociation"
          :commentable="canComment"
          standalone
          @anchor-comment="(assocId, path) => handleAnchorComment(assocId, path)"
        />
        <div
          v-if="canComment && activeAssociation"
          id="internal-discussion"
          ref="commentsCardRef"
          class="scroll-mt-24"
        >
          <ReviewCommentsCard
            :association-id="activeAssociation.id"
            :association-label="commentsAssociationLabel"
            :selected-anchor="selectedAnchor"
            :reload-key="commentsReloadKey"
            @clear-anchor="selectedAnchor = null"
          />
        </div>
      </div>
    </DataState>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import {
  BookOpen,
  Check,
  Download,
  FileJson,
  FileSpreadsheet,
  FileText,
  Share2
} from 'lucide-vue-next'
import { toast } from 'vue-sonner'
import {
  associationKind,
  curationApi,
  RELATIONSHIP_TYPES,
  strengthsFor,
  type Association,
  type NoAssociationAssessment
} from '@/api/curation'
import { geneApi } from '@/api/genes'
import { reviewsApi, type GeneReviewContext, type SubmittedReviewResponse } from '@/api/reviews'
import type { Gene } from '@/types/gene'
import ReportCurationDialog from '@/components/curation/ReportCurationDialog.vue'
import ReviewCommentsCard from '@/components/curation/ReviewCommentsCard.vue'
import ReviewPanel from '@/components/curation/ReviewPanel.vue'
import VolunteerDialog from '@/components/curation/VolunteerDialog.vue'
import GeneCuratedAssociations from '@/components/gene/GeneCuratedAssociations.vue'
import { Chip, DataState, PageHeader, PAGE_CONTAINER } from '@/components/shared'
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator
} from '@/components/ui/breadcrumb'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { associationsCsv, today, useShareExport } from '@/composables/useShareExport'
import { useSeoMeta } from '@/composables/useSeoMeta'
import { useAuthStore } from '@/stores/auth'
import { useReviewDraftsStore } from '@/stores/reviewDrafts'
import { useReviewsStore } from '@/stores/reviews'
import { getPublicBreadcrumbsWithParents } from '@/utils/publicBreadcrumbs'

const props = defineProps<{ symbol: string }>()

const route = useRoute()
const authStore = useAuthStore()
const reviewsStore = useReviewsStore()
const draftsStore = useReviewDraftsStore()
const { copied, copy, download, printPdf } = useShareExport()
const shareUrl = computed(() => `${window.location.origin}/curation/associations/${props.symbol}`)
const exportAs = (kind: 'json' | 'csv') => {
  const name = `${props.symbol}-curated-associations-${today()}`
  if (kind === 'json')
    download(JSON.stringify(records.value, null, 2), 'application/json', `${name}.json`)
  else download(associationsCsv(records.value), 'text/csv', `${name}.csv`)
}

const LINK = 'text-primary underline-offset-4 hover:underline'
const records = ref<Association[]>([])
const noAssociation = ref<NoAssociationAssessment | null>(null)
// For the score line only; a failed gene lookup just hides it
type GeneScore = { evidence_score?: number | null; evidence_tier?: string | null }
const gene = ref<GeneScore | null>(null)
const reviewContext = ref<GeneReviewContext | null>(null)
const selectedAssociationId = ref<number | null>(null)
const selectedAnchor = ref<string | null>(null)
const commentsReloadKey = ref(0)
const commentsCardRef = ref<{
  scrollIntoView?: (_opts?: { behavior?: 'smooth' | 'auto'; block?: 'nearest' }) => void
} | null>(null)
const loading = ref(true)
/** The gene whose records are shown; a later load of the same gene refreshes them in place */
const loadedSymbol = ref<string | null>(null)
const error = ref<Error | null>(null)

// Not the stored role alone: without a session the comments cannot load
const canComment = computed(() => authStore.canReview)

const typeOf = (r: Association) => r.relationship_type ?? 'mendelian'

// Same comparator as GeneCuratedAssociations so left cards and right ReviewPanel tabs match 1-to-1
const sortedRecords = computed(() =>
  [...records.value].sort(
    (a, b) =>
      RELATIONSHIP_TYPES.indexOf(typeOf(a)) - RELATIONSHIP_TYPES.indexOf(typeOf(b)) ||
      strengthsFor(typeOf(a)).indexOf(a.evidence_strength) -
        strengthsFor(typeOf(b)).indexOf(b.evidence_strength) ||
      a.disease_name.localeCompare(b.disease_name)
  )
)

const isOpen = (r: Association) =>
  r.approval_kind === 'ai' && !r.human_reviewed_at && r.review_state === 'in_review'

const activeAssociation = computed<Association | null>(() => {
  if (!sortedRecords.value.length) return null
  if (selectedAssociationId.value !== null) {
    const selected = sortedRecords.value.find(r => r.id === selectedAssociationId.value)
    if (selected) return selected
  }
  return sortedRecords.value.find(isOpen) ?? sortedRecords.value[0] ?? null
})

const hasActiveEvidenceData = computed(() => {
  const ed = activeAssociation.value?.evidence_data
  return Boolean(ed && typeof ed === 'object' && Object.keys(ed).length > 0)
})

const isReviewMode = computed(() =>
  Boolean(
    (reviewContext.value?.assigned || reviewContext.value?.assignment_id != null) &&
    activeAssociation.value
  )
)

const reviewContextLoading = ref(false)
const expectReviewMode = computed(() =>
  Boolean(
    isReviewMode.value ||
    (authStore.displayCanReview && reviewsStore.openSymbolSet.has(props.symbol.toUpperCase()))
  )
)
// Keep the 2-column skeleton visible until reviewContext resolves for an assigned gene
// so the page never flashes 1-column public view and jumps into 2-column review mode.
const pageLoading = computed(
  () =>
    loading.value ||
    (expectReviewMode.value &&
      reviewContext.value === null &&
      (authStore.isInitializing || reviewContextLoading.value))
)

const commentsAssociationLabel = computed(() => {
  const assoc = activeAssociation.value
  if (!assoc || records.value.length <= 1) return undefined
  return `${assoc.disease_name} (${assoc.disease_id})`
})

/** Scrolls to the association's card, or to the element a URL hash names */
function selectAssociation(associationId: number, hash = ''): void {
  selectedAssociationId.value = associationId
  selectedAnchor.value = null
  void nextTick(() => {
    const target = document.getElementById(hash) ?? document.getElementById(`gda-${associationId}`)
    const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    target?.scrollIntoView?.({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'start' })
  })
}

// First load in review mode: the page must show the association that the panel scores
watch(
  () => isReviewMode.value && !pageLoading.value,
  ready => {
    if (!ready || selectedAssociationId.value !== null || !activeAssociation.value) return
    const hash = route.hash.slice(1)
    const linked = sortedRecords.value.find(r => hash.endsWith(`-${r.id}`))
    const { id } = linked ?? activeAssociation.value
    if (hash || id !== sortedRecords.value[0]?.id) selectAssociation(id, hash)
    else selectedAssociationId.value = id
  }
)

function handleAnchorComment(associationId: number, path: string): void {
  selectedAssociationId.value = associationId
  selectedAnchor.value = path
  void nextTick(() => {
    commentsCardRef.value?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' })
  })
}

const pendingCount = computed(
  () =>
    records.value.filter(
      r =>
        r.approval_kind === 'ai' &&
        !r.human_reviewed_at &&
        (!r.review_state || r.review_state === 'in_review')
    ).length
)

const pageDescription = computed(() => {
  if (!isReviewMode.value || !reviewContext.value) {
    return 'Expert-reviewed gene–disease associations'
  }
  const { batch_position: pos, batch_total: total, assignment_state: state } = reviewContext.value
  const statusText =
    state === 'completed'
      ? 'completed'
      : state === 'declined'
        ? 'returned to pool'
        : state === 'withdrawn'
          ? 'no longer assigned to you'
          : `${pendingCount.value} ${pendingCount.value === 1 ? 'association' : 'associations'} to review`
  return pos != null && total != null
    ? `Gene ${pos} of ${total} in your batch · ${statusText}`
    : statusText
})

const breadcrumbs = computed(() =>
  getPublicBreadcrumbsWithParents(
    isReviewMode.value
      ? [
          { title: 'My reviews', to: '/reviews' },
          { title: props.symbol, to: `/curation/associations/${props.symbol}` }
        ]
      : [
          { title: 'Curated Associations', to: '/curation/associations' },
          { title: props.symbol, to: `/curation/associations/${props.symbol}` }
        ]
  )
)

useSeoMeta({
  title: computed(() => `${props.symbol} expert-reviewed gene–disease associations`),
  description: computed(
    () =>
      `Expert-reviewed kidney gene–disease associations for ${props.symbol}: classification, inheritance, points, provenance and diagnostics.`
  ),
  canonicalPath: computed(() => `/curation/associations/${props.symbol}`)
})

const DECISION_TOASTS: Record<SubmittedReviewResponse['decision'], string> = {
  release: 'Record released as human-reviewed.',
  release_minor_edits: 'Review saved: minor edits requested.',
  do_not_release: 'Record marked as under expert discussion.',
  outside_expertise: 'Marked as outside your expertise.'
}
const CHANGED_TOASTS: Partial<typeof DECISION_TOASTS> = {
  release: 'Review changed: record released as human-reviewed.',
  release_minor_edits: 'Review changed: minor edits requested.',
  do_not_release: 'Review changed: record marked as under expert discussion.'
}

/** Associations a refresh no longer returned, while the reviewer was working on them */
const withdrawn = ref<Association[]>([])
const withdrawnRef = ref<Array<{ focus: () => void }>>([])
let reloadingId: number | null = null

/** Review comment and discussion note that were not sent */
const unsentTexts = (id: number): string[] =>
  [draftsStore.reviewDraft(id)?.comment, draftsStore.commentDraft(`association:${id}`).body].filter(
    (text): text is string => Boolean(text?.trim())
  )
function dismissWithdrawn(id: number): void {
  draftsStore.saveReviewDraft(id, null)
  draftsStore.saveCommentDraft(`association:${id}`, null)
  withdrawn.value = withdrawn.value.filter(r => r.id !== id)
}
function noteWithdrawn(before: Association[], after: Association[]): void {
  const gone = before.filter(r => r.id === reloadingId || unsentTexts(r.id).length > 0)
  withdrawn.value = [...withdrawn.value, ...gone].filter(r => !after.some(a => a.id === r.id))
  // The Reload button went with the record
  if (withdrawn.value.some(r => r.id === reloadingId))
    void nextTick(() => withdrawnRef.value.at(-1)?.focus())
}

// Only the latest request may write: a slow answer for the previous gene is dropped
let publicSeq = 0
/** Skeleton on the first load of a gene; a refresh keeps the page, and any input, in place */
const loadPublic = async () => {
  const symbol = props.symbol
  const seq = ++publicSeq
  const refreshing = loadedSymbol.value === symbol
  if (!refreshing) {
    loading.value = true
    error.value = null
  }
  try {
    const [list, g] = await Promise.all([
      curationApi.listPublished({ gene_symbol: symbol }),
      // The gene endpoint also returns the score and tier, which Gene does not declare
      (geneApi.getGene(symbol) as Promise<Gene & GeneScore>).catch(() => null)
    ])
    if (seq !== publicSeq) return
    if (refreshing) noteWithdrawn(records.value, list.data)
    records.value = list.data
    noAssociation.value = list.no_association ?? null
    if (g || !refreshing) gene.value = g
    loadedSymbol.value = symbol
  } catch (e) {
    if (seq !== publicSeq) return
    if (refreshing) toast.error('Could not refresh the record. Please try again.')
    else error.value = e instanceof Error ? e : new Error(String(e))
  } finally {
    if (seq === publicSeq) loading.value = false
  }
}

let contextSeq = 0
const loadReviewContext = async () => {
  const seq = ++contextSeq
  if (!authStore.canReview) {
    reviewContext.value = null
    reviewContextLoading.value = false
    return
  }
  reviewContextLoading.value = true
  try {
    const context = await reviewsApi.getGeneContext(props.symbol)
    if (seq !== contextSeq) return
    const held = reviewContext.value
    // The gene was taken back while the reviewer had it open: say so, and keep unsent text in view
    reviewContext.value =
      held?.assignment_id != null && context.assignment_id == null
        ? { ...held, assigned: false, assignment_state: 'withdrawn' }
        : context
  } catch {
    // First load: the public view. Refresh: keep the context, or the review panel would close
  } finally {
    if (seq === contextSeq) reviewContextLoading.value = false
  }
}

const load = async () => {
  await Promise.all([loadPublic(), loadReviewContext()])
}

/** After a 409: stay on this association even if the change took it off the open ones */
const reloadRecord = async () => {
  commentsReloadKey.value++
  reloadingId = selectedAssociationId.value = activeAssociation.value?.id ?? null
  await load()
  reloadingId = null
}

const onReviewSubmitted = async (res: SubmittedReviewResponse) => {
  // False when the reviewer opened another association meanwhile: leave them there
  const stillShown = activeAssociation.value?.id === res.association_id
  // An earlier review of a record that is in review again does not make this one a change
  const changed =
    Boolean(reviewContext.value?.reviews_by_association[res.association_id]) &&
    !records.value.some(r => r.id === res.association_id && isOpen(r))
  // Show the decision at once; the refresh below brings the rest (e.g. the public credit)
  const { association_updated_at: updated_at, review_state, human_reviewed_at } = res
  records.value = records.value.map(r =>
    r.id === res.association_id ? { ...r, updated_at, review_state, human_reviewed_at } : r
  )
  if (reviewContext.value) {
    reviewContext.value = {
      ...reviewContext.value,
      assignment_state: res.assignment_state,
      reviews_by_association: {
        ...reviewContext.value.reviews_by_association,
        [res.association_id]: res
      }
    }
  }
  const next =
    stillShown && !changed && res.assignment_state === 'assigned'
      ? sortedRecords.value.find(isOpen)
      : undefined
  if (next) selectAssociation(next.id)
  else if (stillShown) selectedAssociationId.value = res.association_id
  const sameDisease = records.value.filter(r => r.disease_name === next?.disease_name).length > 1
  toast.success(
    (changed && CHANGED_TOASTS[res.decision]) ||
      (DECISION_TOASTS[res.decision] ?? 'Review submitted.'),
    {
      description:
        next && `Next: ${next.disease_name}${sameDisease ? ` (${associationKind(next)})` : ''}`
    }
  )
  await Promise.all([load(), reviewsStore.refreshOpenCount()])
}

watch(
  () => props.symbol,
  (symbol, prev) => {
    if (prev && symbol !== prev) {
      // Never show the previous gene's data under the new symbol
      selectedAssociationId.value = null
      selectedAnchor.value = null
      reviewContext.value = null
      loadedSymbol.value = null
      records.value = []
      withdrawn.value = []
      noAssociation.value = null
      gene.value = null
    }
    if (authStore.user?.id && authStore.displayCanReview) {
      reviewsStore.hydrateFromCache(authStore.user.id)
    }
    void loadPublic()
    void loadReviewContext()
  },
  { immediate: true }
)

watch(
  () => authStore.canReview,
  canRev => {
    if (canRev || !authStore.isInitializing) void loadReviewContext()
  }
)
</script>
