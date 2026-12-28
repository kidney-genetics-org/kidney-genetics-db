<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { BookOpen, CircleX, ClipboardCheck, TriangleAlert, X } from 'lucide-vue-next'
import { associationKind } from '@/api/curation'
import {
  CLINICAL_GROUP_LABELS,
  reviewsApi,
  type MyQueueResponse,
  type QueueAssociationItem,
  type QueueGeneRow
} from '@/api/reviews'
import { useAuthStore } from '@/stores/auth'
import { useReviewsStore } from '@/stores/reviews'
import { loadVideos, useVideos } from '@/composables/useVideos'
import { getApiErrorMessage } from '@/utils/apiError'
import { Chip, DataState, OntologyTerm, PageHeader, PAGE_CONTAINER } from '@/components/shared'
import { plural } from '@/components/evidence/evidenceMeta'
import ReviewChip from '@/components/curation/ReviewChip.vue'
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
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow
} from '@/components/ui/table'

const authStore = useAuthStore()
const reviewsStore = useReviewsStore()
const { manifest: videoManifest } = useVideos()

const LINK = 'text-primary underline-offset-4 hover:underline'
const ONBOARDING_STORAGE_KEY = 'kgdb-reviews-onboarding-dismissed'

function readOnboardingDismissed(): boolean {
  try {
    return (
      typeof localStorage !== 'undefined' && localStorage.getItem(ONBOARDING_STORAGE_KEY) === 'true'
    )
  } catch {
    return false
  }
}

const onboardingDismissed = ref(readOnboardingDismissed())

function dismissOnboarding(): void {
  onboardingDismissed.value = true
  try {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, 'true')
  } catch {
    // Ignore storage errors in restricted environments
  }
}

const queue = ref<MyQueueResponse | null>(null)
const loading = ref(true)
const error = ref('')
const pulling = ref(false)
const pullError = ref('')
const selectedGroup = ref('')

const headerDescription = computed(() => {
  if (!queue.value?.batch_number) {
    return 'Pull a batch of 10 genes from your clinical group to start reviewing.'
  }
  const group = queue.value.clinical_group
  const groupLabel = (group && CLINICAL_GROUP_LABELS[group]) || group || ''
  return `Batch ${queue.value.batch_number} · ${groupLabel} · ${queue.value.total_genes} ${plural(queue.value.total_genes, 'gene')}`
})

const progressPct = computed(() => {
  if (!queue.value || queue.value.total_genes <= 0) return 0
  return Math.round((queue.value.done_genes / queue.value.total_genes) * 100)
})

const firstAssignedId = computed(
  () => queue.value?.rows.find(row => row.state === 'assigned')?.assignment_id ?? null
)

function groupLabel(key: string): string {
  return CLINICAL_GROUP_LABELS[key] ?? key
}

/** One table line per association; a gene without any still gets its line */
function tableLines(row: QueueGeneRow): (QueueAssociationItem | null)[] {
  return row.associations.length ? row.associations : [null]
}

async function load() {
  loading.value = true
  error.value = ''
  pullError.value = ''
  try {
    const data = await reviewsApi.getMyQueue()
    queue.value = data
    if (!selectedGroup.value || !data.available_groups.includes(selectedGroup.value)) {
      selectedGroup.value = data.clinical_group ?? data.available_groups[0] ?? ''
    }
    void reviewsStore.refreshOpenCount()
  } catch (err: unknown) {
    error.value = getApiErrorMessage(err, 'Could not load your review queue.')
  } finally {
    loading.value = false
  }
}

async function pullNext() {
  pullError.value = ''
  pulling.value = true
  try {
    const group = selectedGroup.value || queue.value?.available_groups[0]
    await reviewsApi.pullNextBatch(group || undefined)
    await load()
  } catch (err: unknown) {
    pullError.value = getApiErrorMessage(err, 'Could not pull a new batch.')
  } finally {
    pulling.value = false
  }
}

onMounted(() => {
  void load()
  void loadVideos()
})
</script>

<template>
  <div :class="PAGE_CONTAINER">
    <PageHeader title="My reviews" :description="headerDescription">
      <template #breadcrumb>
        <Breadcrumb>
          <BreadcrumbList>
            <BreadcrumbItem>
              <BreadcrumbLink as-child><RouterLink to="/">Home</RouterLink></BreadcrumbLink>
            </BreadcrumbItem>
            <BreadcrumbSeparator />
            <BreadcrumbItem><BreadcrumbPage>My reviews</BreadcrumbPage></BreadcrumbItem>
          </BreadcrumbList>
        </Breadcrumb>
      </template>
      <template #actions>
        <Button variant="outline" size="sm" as-child>
          <RouterLink to="/curation/guide">
            <BookOpen class="size-4" aria-hidden="true" />
            Reviewer guide
          </RouterLink>
        </Button>
      </template>
    </PageHeader>

    <Card v-if="!onboardingDismissed" data-testid="reviews-onboarding" class="mb-4 gap-3 p-4">
      <div class="flex items-start justify-between gap-3">
        <h2 class="text-sm font-semibold text-foreground">Quick start for expert reviewers</h2>
        <button
          type="button"
          aria-label="Dismiss quick start"
          title="Dismiss quick start"
          class="inline-flex size-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          @click="dismissOnboarding"
        >
          <X class="size-4" aria-hidden="true" />
        </button>
      </div>
      <ol class="grid gap-3 text-sm sm:grid-cols-3">
        <li class="space-y-0.5">
          <p class="font-medium text-foreground">1. Set ORCID &amp; credit on Profile</p>
          <p class="text-xs text-muted-foreground">
            Add your ORCID iD and public-credit preference on your
            <RouterLink to="/profile" :class="LINK">Profile</RouterLink>.
          </p>
        </li>
        <li class="space-y-0.5">
          <p class="font-medium text-foreground">2. Pull a batch of 10 genes</p>
          <p class="text-xs text-muted-foreground">
            Pull genes from your clinical group and work through them at your own pace.
          </p>
        </li>
        <li class="space-y-0.5">
          <p class="font-medium text-foreground">
            3. Inspect lumping/splitting &amp; evidence, then score
          </p>
          <p class="text-xs text-muted-foreground">
            Audit precuration rationale and evidence rows, score 0–10, and submit your decision.
          </p>
        </li>
      </ol>
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <RouterLink to="/curation/guide" :class="LINK">Read the Reviewer guide</RouterLink>
        <RouterLink v-if="videoManifest" to="/tutorials#07-expert-review" :class="LINK">
          Watch the expert review walkthrough
        </RouterLink>
      </div>
    </Card>

    <div
      v-if="authStore.isAuthenticated && !authStore.user?.orcid"
      data-testid="missing-orcid-reminder"
      role="status"
      class="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning/30 bg-warning-subtle px-4 py-2.5 text-sm"
    >
      <p class="flex items-center gap-2 text-foreground">
        <TriangleAlert class="size-4 shrink-0 text-warning" aria-hidden="true" />
        <span>Add your ORCID iD before releasing records so your public credit links cleanly.</span>
      </p>
      <RouterLink to="/profile" class="font-medium text-primary underline-offset-4 hover:underline">
        Add ORCID on Profile
      </RouterLink>
    </div>

    <div
      v-if="pullError"
      role="alert"
      class="mb-4 flex items-center gap-3 rounded-lg border border-danger/30 bg-danger-subtle p-4 text-sm"
    >
      <CircleX class="size-5 shrink-0 text-danger" aria-hidden="true" />
      <p class="min-w-0 flex-1 break-words text-foreground">{{ pullError }}</p>
    </div>

    <div v-if="!loading && !error && queue?.batch_number" class="mb-4 flex flex-col gap-1.5">
      <div class="flex flex-wrap items-center justify-between gap-2 text-sm">
        <span>
          <strong class="font-semibold"
            >{{ queue.done_genes }} of {{ queue.total_genes }}
            {{ plural(queue.total_genes, 'gene') }}</strong
          >
          done in batch {{ queue.batch_number }}
        </span>
        <span v-if="queue.open_genes > 0" class="text-muted-foreground">
          The next batch opens when this one is done
        </span>
        <div v-else-if="queue.can_pull_next" class="flex flex-wrap items-center gap-2">
          <Select v-if="queue.available_groups.length > 1" v-model="selectedGroup">
            <SelectTrigger aria-label="Clinical group" class="min-h-11 w-56">
              <SelectValue placeholder="Choose a clinical group" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem v-for="group in queue.available_groups" :key="group" :value="group">
                {{ groupLabel(group) }}
              </SelectItem>
            </SelectContent>
          </Select>
          <Button class="min-h-11" :disabled="pulling" @click="pullNext">
            {{ pulling ? 'Pulling…' : 'Pull next batch' }}
          </Button>
        </div>
      </div>
      <div
        role="progressbar"
        :aria-valuenow="progressPct"
        aria-valuemin="0"
        aria-valuemax="100"
        aria-label="Batch progress"
        class="h-2 w-full overflow-hidden rounded-full bg-muted"
      >
        <div
          class="h-full rounded-full bg-primary transition-[width] duration-300"
          :style="{ width: `${progressPct}%` }"
        />
      </div>
    </div>

    <DataState
      :loading="loading"
      :error="error"
      error-title="Could not load your review queue"
      :empty="!queue || !queue.rows.length"
      @retry="load"
    >
      <template #empty>
        <ClipboardCheck class="size-6 text-muted-foreground" aria-hidden="true" />
        <template v-if="queue && !queue.batch_number && queue.can_pull_next">
          <p class="max-w-[50ch] text-sm text-muted-foreground">
            Pull a batch of 10 genes from your clinical group to start reviewing.
          </p>
          <div class="mt-2 flex flex-wrap items-center justify-center gap-3">
            <Select v-if="queue.available_groups.length > 1" v-model="selectedGroup">
              <SelectTrigger aria-label="Clinical group" class="min-h-11 w-56">
                <SelectValue placeholder="Choose a clinical group" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem v-for="group in queue.available_groups" :key="group" :value="group">
                  {{ groupLabel(group) }}
                </SelectItem>
              </SelectContent>
            </Select>
            <Button class="min-h-11" :disabled="pulling" @click="pullNext">
              {{ pulling ? 'Pulling…' : 'Pull first batch' }}
            </Button>
          </div>
        </template>
        <p v-else class="text-sm text-muted-foreground">
          No genes are currently assigned to your review queue.
        </p>
      </template>

      <div class="space-y-3 md:hidden" data-testid="queue-mobile-cards">
        <Card
          v-for="row in queue?.rows"
          :key="row.assignment_id"
          data-testid="queue-mobile-card"
          class="gap-3 p-4"
        >
          <div class="flex items-center justify-between gap-3">
            <RouterLink
              :to="`/curation/associations/${row.gene_symbol}`"
              :class="`${LINK} text-base font-semibold`"
            >
              {{ row.gene_symbol }}
            </RouterLink>
            <Button
              v-if="row.state === 'assigned' && row.assignment_id === firstAssignedId"
              size="sm"
              as-child
            >
              <RouterLink :to="`/curation/associations/${row.gene_symbol}`">Review</RouterLink>
            </Button>
            <Button v-else-if="row.state === 'assigned'" variant="outline" size="sm" as-child>
              <RouterLink :to="`/curation/associations/${row.gene_symbol}`">Review</RouterLink>
            </Button>
            <Button v-else variant="outline" size="sm" as-child>
              <RouterLink :to="`/curation/associations/${row.gene_symbol}`">Open</RouterLink>
            </Button>
          </div>

          <div class="space-y-1.5 text-sm">
            <div
              v-for="assoc in row.associations"
              :key="assoc.association_id"
              class="flex flex-wrap items-center gap-2"
            >
              <OntologyTerm :id="assoc.disease_id" :name="assoc.disease_name" />
              <span class="text-xs text-muted-foreground">{{ associationKind(assoc) }}</span>
              <Chip :classification="assoc.evidence_strength" />
              <span class="text-xs text-muted-foreground tabular-nums">
                Score:
                <strong class="font-semibold text-foreground">{{ assoc.your_score ?? '–' }}</strong>
              </span>
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-1.5 border-t pt-2.5 text-xs">
            <Chip v-if="row.state === 'declined'" kind="neutral" label="Returned to pool" />
            <template v-else>
              <ReviewChip
                v-for="assoc in row.associations"
                :key="assoc.association_id"
                :record="assoc"
              />
            </template>
          </div>
        </Card>
      </div>

      <Card class="hidden gap-0 overflow-hidden py-0 md:block">
        <Table class="min-w-[820px]">
          <TableHeader>
            <TableRow class="hover:bg-transparent">
              <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                Gene
              </TableHead>
              <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                Disease and AI class
              </TableHead>
              <TableHead class="px-4 py-2.5 text-right text-xs font-medium text-muted-foreground">
                Your score
              </TableHead>
              <TableHead class="px-4 py-2.5 text-xs font-medium text-muted-foreground">
                Status
              </TableHead>
              <TableHead class="px-4 py-2.5 text-right">
                <span class="sr-only">Action</span>
              </TableHead>
            </TableRow>
          </TableHeader>
          <!-- One table row per association keeps its disease, score and status on one line -->
          <TableBody
            v-for="row in queue?.rows"
            :key="row.assignment_id"
            class="border-b border-black/[0.04] transition-colors last:border-0 hover:bg-muted/50 dark:border-white/[0.06]"
          >
            <TableRow
              v-for="(assoc, i) in tableLines(row)"
              :key="assoc?.association_id ?? 'none'"
              :class="['border-0 hover:bg-transparent', i > 0 && '[&>td]:pt-0']"
            >
              <TableCell
                v-if="i === 0"
                :rowspan="tableLines(row).length"
                class="px-4 py-3 align-top font-semibold whitespace-nowrap"
              >
                <RouterLink :to="`/curation/associations/${row.gene_symbol}`" :class="LINK">
                  {{ row.gene_symbol }}
                </RouterLink>
              </TableCell>
              <TableCell class="px-4 py-3 align-top whitespace-normal">
                <div v-if="assoc" class="flex flex-wrap items-center gap-2">
                  <OntologyTerm :id="assoc.disease_id" :name="assoc.disease_name" />
                  <span class="text-xs text-muted-foreground">{{ associationKind(assoc) }}</span>
                  <Chip :classification="assoc.evidence_strength" />
                </div>
              </TableCell>
              <TableCell class="px-4 py-3 text-right align-top tabular-nums whitespace-nowrap">
                <span v-if="typeof assoc?.your_score === 'number'" class="font-semibold">
                  {{ assoc.your_score }}
                </span>
                <span v-else class="text-muted-foreground">–</span>
              </TableCell>
              <TableCell class="px-4 py-3 align-top">
                <template v-if="row.state === 'declined'">
                  <Chip v-if="i === 0" kind="neutral" label="Returned to pool" />
                </template>
                <ReviewChip v-else-if="assoc" :record="assoc" />
              </TableCell>
              <TableCell
                v-if="i === 0"
                :rowspan="tableLines(row).length"
                class="px-4 py-3 text-right align-top whitespace-nowrap"
              >
                <Button
                  v-if="row.state === 'assigned' && row.assignment_id === firstAssignedId"
                  size="sm"
                  as-child
                >
                  <RouterLink :to="`/curation/associations/${row.gene_symbol}`">Review</RouterLink>
                </Button>
                <Button v-else-if="row.state === 'assigned'" variant="outline" size="sm" as-child>
                  <RouterLink :to="`/curation/associations/${row.gene_symbol}`">Review</RouterLink>
                </Button>
                <RouterLink
                  v-else
                  :to="`/curation/associations/${row.gene_symbol}`"
                  class="text-sm text-primary underline-offset-4 hover:underline"
                >
                  Open
                </RouterLink>
              </TableCell>
            </TableRow>
          </TableBody>
        </Table>
      </Card>
    </DataState>

    <section
      v-if="!loading && !error && queue?.earlier_rows.length"
      data-testid="earlier-reviews"
      aria-labelledby="earlier-reviews-heading"
      class="mt-6 space-y-2"
    >
      <h2 id="earlier-reviews-heading" class="text-lg font-semibold">Earlier reviews</h2>
      <p class="text-sm text-muted-foreground">
        Genes you reviewed in other batches. Open one to read or change your review.
      </p>
      <Card class="gap-0 py-0">
        <ul class="divide-y divide-border">
          <li
            v-for="row in queue.earlier_rows"
            :key="row.assignment_id"
            class="flex flex-wrap items-start gap-x-4 gap-y-2 px-4 py-3 text-sm"
          >
            <RouterLink
              :to="`/curation/associations/${row.gene_symbol}`"
              :class="`${LINK} w-24 font-semibold`"
            >
              {{ row.gene_symbol }}
            </RouterLink>
            <ul class="min-w-0 flex-1 space-y-1.5">
              <li
                v-for="assoc in row.associations"
                :key="assoc.association_id"
                class="flex flex-wrap items-center gap-2"
              >
                <OntologyTerm :id="assoc.disease_id" :name="assoc.disease_name" />
                <span class="text-xs text-muted-foreground">{{ associationKind(assoc) }}</span>
                <ReviewChip :record="assoc" />
                <span v-if="typeof assoc.your_score === 'number'" class="tabular-nums">
                  Your score: <strong class="font-semibold">{{ assoc.your_score }}</strong>
                </span>
              </li>
            </ul>
            <RouterLink :to="`/curation/associations/${row.gene_symbol}`" :class="LINK">
              Open
            </RouterLink>
          </li>
        </ul>
      </Card>
    </section>

    <p data-testid="credit-consent-footer" class="mt-4 text-sm text-muted-foreground">
      Not your field? Use “Outside my expertise” on the record; the gene goes back to the pool. Your
      scores and comments stay internal. Public attribution (name and ORCID) appears on released
      records only when you opt in on Profile.<template v-if="!authStore.user?.display_consent">
        {{ ' ' }}
        <RouterLink to="/profile" class="text-primary underline-offset-4 hover:underline">
          Manage public credit consent in your profile
        </RouterLink>
      </template>
    </p>
  </div>
</template>
