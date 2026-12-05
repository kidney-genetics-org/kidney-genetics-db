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

    <DataState
      :loading="loading"
      :error="error"
      error-title="Could not load the associations"
      :empty="!records.length && !noAssociation"
      :empty-message="`No published expert-reviewed associations for ${symbol}.`"
      min-height="24rem"
      @retry="load"
    >
      <template #loading>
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
          @reload="load"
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
            @clear-anchor="selectedAnchor = null"
          />
        </div>
      </div>
    </DataState>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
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
  curationApi,
  RELATIONSHIP_TYPES,
  strengthsFor,
  type Association,
  type NoAssociationAssessment
} from '@/api/curation'
import { geneApi } from '@/api/genes'
import { reviewsApi, type GeneReviewContext, type SubmittedReviewResponse } from '@/api/reviews'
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
import { useReviewsStore } from '@/stores/reviews'
import { getPublicBreadcrumbsWithParents } from '@/utils/publicBreadcrumbs'

const props = defineProps<{ symbol: string }>()

const authStore = useAuthStore()
const reviewsStore = useReviewsStore()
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
const gene = ref<{ evidence_score?: number | null; evidence_tier?: string | null } | null>(null)
const reviewContext = ref<GeneReviewContext | null>(null)
const selectedAssociationId = ref<number | null>(null)
const selectedAnchor = ref<string | null>(null)
const commentsCardRef = ref<{
  scrollIntoView?: (_opts?: { behavior?: 'smooth' | 'auto'; block?: 'nearest' }) => void
} | null>(null)
const loading = ref(true)
const error = ref<Error | null>(null)

const canComment = computed(() =>
  ['reviewer', 'curator', 'admin'].includes(authStore.user?.role ?? '')
)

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

const activeAssociation = computed<Association | null>(() => {
  if (!sortedRecords.value.length) return null
  if (selectedAssociationId.value !== null) {
    const selected = sortedRecords.value.find(r => r.id === selectedAssociationId.value)
    if (selected) return selected
  }
  return (
    sortedRecords.value.find(
      r => r.approval_kind === 'ai' && !r.human_reviewed_at && r.review_state === 'in_review'
    ) ??
    sortedRecords.value.find(r => r.approval_kind === 'ai' && !r.human_reviewed_at) ??
    sortedRecords.value[0] ??
    null
  )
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

const commentsAssociationLabel = computed(() => {
  const assoc = activeAssociation.value
  if (!assoc || records.value.length <= 1) return undefined
  return `${assoc.disease_name} (${assoc.disease_id})`
})

function selectAssociation(associationId: number): void {
  selectedAssociationId.value = associationId
  selectedAnchor.value = null
  void nextTick(() => {
    document
      .getElementById(`gda-${associationId}`)
      ?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
  })
}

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

const load = async () => {
  loading.value = true
  error.value = null
  try {
    const [list, g, ctx] = await Promise.all([
      curationApi.listPublished({ gene_symbol: props.symbol }),
      geneApi.getGene(props.symbol).catch(() => null),
      authStore.canReview
        ? reviewsApi.getGeneContext(props.symbol).catch(() => null)
        : Promise.resolve(null)
    ])
    records.value = list.data
    noAssociation.value = list.no_association ?? null
    gene.value = g
    reviewContext.value = ctx
  } catch (e) {
    error.value = e instanceof Error ? e : new Error(String(e))
  } finally {
    loading.value = false
  }
}

const onReviewSubmitted = async (res: SubmittedReviewResponse) => {
  toast.success(DECISION_TOASTS[res.decision] ?? 'Review submitted.')
  await Promise.all([load(), reviewsStore.refreshOpenCount()])
}

watch(
  () => [props.symbol, authStore.canReview] as const,
  ([symbol], prev) => {
    if (prev && symbol !== prev[0]) {
      selectedAssociationId.value = null
      selectedAnchor.value = null
    }
    void load()
  },
  { immediate: true }
)
</script>
