<script setup lang="ts">
/** Sticky review panel for an assigned domain expert on CuratedGene (Phase 0). */
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  ArrowRight,
  CircleCheck,
  ExternalLink,
  HelpCircle,
  MessageSquare,
  Pencil
} from 'lucide-vue-next'
import { toast } from 'vue-sonner'
import { associationKind, isPublicUrl, type Association } from '@/api/curation'
import {
  QUICK_COMMENT_TEMPLATES,
  REVIEW_CHECK_ITEMS,
  SCORE_ANCHORS,
  reviewsApi,
  type AssignmentState,
  type ExistingReviewSummary,
  type ReviewChecks,
  type ReviewDecision,
  type SubmittedReviewResponse
} from '@/api/reviews'
import ReviewChip from '@/components/curation/ReviewChip.vue'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle
} from '@/components/ui/alert-dialog'
import { Button, buttonVariants } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useAuthStore } from '@/stores/auth'
import { emptyChecks, useReviewDraftsStore, type ReviewDraft } from '@/stores/reviewDrafts'
import { useReviewsStore } from '@/stores/reviews'
import { getApiErrorMessage } from '@/utils/apiError'

const props = defineProps<{
  association: Association
  associations?: Association[]
  existingReview?: ExistingReviewSummary | null
  assignmentState?: AssignmentState | null
  batchPosition?: number | null
  batchTotal?: number | null
  nextGeneSymbol?: string | null
}>()

const emit = defineEmits<{
  submitted: [SubmittedReviewResponse]
  'select-association': [number]
  reload: []
}>()

const SCORES = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10] as const

const DECISION_LABELS: Record<ReviewDecision, string> = {
  release: 'Released',
  release_minor_edits: 'Release after minor edits',
  do_not_release: 'Do not release: discuss',
  outside_expertise: 'Outside my expertise'
}

const authStore = useAuthStore()

const publicCreditLabel = computed(() => {
  const user = authStore.user
  if (user?.display_consent) {
    const name = user.full_name || user.username
    return `On (${name}${user.orcid ? ` · ${user.orcid}` : ''})`
  }
  return 'Off (anonymous)'
})

const draftsStore = useReviewDraftsStore()
const reviewsStore = useReviewsStore()

// The draft store is the form's only state, so input always belongs to the shown association
const draft = computed<ReviewDraft>(
  () =>
    draftsStore.reviewDraft(props.association.id) ?? {
      checks: emptyChecks(),
      score: null,
      comment: '',
      recordVersion: props.association.updated_at
    }
)
function editDraft(changes: Partial<ReviewDraft>): void {
  if (locked.value) return
  reloading = false
  draftsStore.saveReviewDraft(props.association.id, { ...draft.value, ...changes })
}
/** The record moved on since this draft was started: nothing may be decided until that is seen */
const recordChanged = computed(() => draft.value.recordVersion !== props.association.updated_at)
// Ticks confirm content that has since changed, so they never carry over
const checks = computed(() => (recordChanged.value ? emptyChecks() : draft.value.checks))
const score = computed(() => draft.value.score)
const comment = computed({
  get: () => draft.value.comment,
  set: value => editDraft({ comment: value })
})
function acknowledgeChange(): void {
  editDraft({ recordVersion: props.association.updated_at, checks: emptyChecks() })
  // The button is gone now, and the checks are what comes next
  void nextTick(() => checkAllRef.value?.focus())
}

/** Association whose decision is on its way */
const submittingId = ref<number | null>(null)
/** The submitted form is frozen: what is typed after the click would not be sent */
const locked = computed(() => submittingId.value === props.association.id)

interface Failure {
  message: string
  conflict: boolean
  /** Record version it happened on; a newer version answers it */
  version: string
}
/** Why the last decision was not sent, by association */
const failures = ref<Record<number, Failure>>({})
const shownFailure = computed(() => {
  const failure = failures.value[props.association.id]
  return failure?.version === props.association.updated_at ? failure : null
})
function fail(message: string): void {
  const { id, updated_at: version } = props.association
  failures.value[id] = { message, conflict: false, version }
}
const showRubric = ref(false)
type Focusable = { focus: () => void }

const commentRef = ref<Focusable | null>(null)
const noticeRef = ref<Focusable | null>(null)
const closedRef = ref<Focusable | null>(null)
const revisionRef = ref<Focusable | null>(null)
const checkAllRef = ref<Focusable | null>(null)
const scoreButtons = ref<Array<Focusable | null>>([])

let openedAt = Date.now()
let unmounted = false
onUnmounted(() => {
  unmounted = true
})

/** A reload was asked for, and the reviewer has not gone on since */
let reloading = false
function reload(): void {
  reloading = true
  emit('reload')
}

const isDecided = computed(() =>
  Boolean(
    props.existingReview &&
    (props.association.human_reviewed_at ||
      props.association.review_state !== 'in_review' ||
      (props.assignmentState && props.assignmentState !== 'assigned'))
  )
)

const canRevise = computed(
  () =>
    isDecided.value &&
    props.existingReview?.decision !== 'outside_expertise' &&
    !props.existingReview?.revision_blocked
)
/** Association whose submitted review is open for changes */
const revisingId = ref<number | null>(null)
const isRevising = computed(() => canRevise.value && revisingId.value === props.association.id)
/** A stored draft would change the submitted review */
const hasUnsentChange = computed(() => {
  const review = props.existingReview
  const stored = draftsStore.reviewDraft(props.association.id)
  if (!review || !stored) return false
  return (
    stored.score !== review.score ||
    stored.comment.trim() !== (review.comment ?? '').trim() ||
    REVIEW_CHECK_ITEMS.some(({ key }) => stored.checks[key] !== review.checks[key])
  )
})
const confirmingDiscard = ref(false)

function startRevision(): void {
  const { id, updated_at: recordVersion } = props.association
  const review = props.existingReview
  if (!review) return
  // An unsent change from earlier goes on where it was left
  if (!draftsStore.reviewDraft(id)) {
    draftsStore.saveReviewDraft(id, {
      checks: { ...review.checks },
      score: review.score,
      comment: review.comment ?? '',
      recordVersion
    })
  }
  revisingId.value = id
  // Not a control: a second Enter must not change the review
  void nextTick(() => revisionRef.value?.focus())
}

function cancelRevision(): void {
  if (hasUnsentChange.value) confirmingDiscard.value = true
  else discardRevision()
}

function discardRevision(): void {
  confirmingDiscard.value = false
  draftsStore.saveReviewDraft(props.association.id, null)
  delete failures.value[props.association.id]
  revisingId.value = null
  void nextTick(() => closedRef.value?.focus())
}

const showExistingSummary = computed(() => isDecided.value && !isRevising.value)

const isClosedWithoutReview = computed(
  () => !isDecided.value && Boolean(props.assignmentState && props.assignmentState !== 'assigned')
)

const isClosed = computed(() => showExistingSummary.value || isClosedWithoutReview.value)

// The reload takes the focused button away: move focus to what it brought. The record and the
// assignment arrive separately, so this can happen twice.
watch(
  () => [props.association.id, props.association.updated_at, isClosed.value],
  ([id], [previousId]) => {
    if (id !== previousId) {
      openedAt = Date.now()
      reloading = false
      confirmingDiscard.value = false
    }
    if (!reloading) return
    void nextTick(() => (isClosed.value ? closedRef : noticeRef).value?.focus())
  }
)

const canRelease = computed(() => score.value !== null && score.value >= 7)

const decisionsDisabled = computed(() => submittingId.value !== null || recordChanged.value)

const allChecked = computed(() => REVIEW_CHECK_ITEMS.every(item => checks.value[item.key]))

function toggleAllChecks(): void {
  const next = !allChecked.value
  const all = emptyChecks()
  for (const item of REVIEW_CHECK_ITEMS) all[item.key] = next
  editDraft({ checks: all })
}

function setCheck(key: keyof ReviewChecks, event: Event): void {
  const { checked } = event.target as HTMLInputElement
  editDraft({ checks: { ...checks.value, [key]: checked } })
}

function insertTemplate(template: string): void {
  comment.value = comment.value.trim() ? `${comment.value.trimEnd()}\n${template}` : template
  commentRef.value?.focus()
}

const SCORE_REQUIRED = 'Please select an agreement score from 0 to 10.'

function selectScore(value: number): void {
  editDraft({ score: value })
  if (shownFailure.value?.message === SCORE_REQUIRED) delete failures.value[props.association.id]
}

function setScoreButtonRef(el: unknown, index: number): void {
  scoreButtons.value[index] =
    el && typeof (el as Focusable).focus === 'function' ? (el as Focusable) : null
}

function onScoreKeydown(event: KeyboardEvent, current: number): void {
  let next: number | null = null
  if (event.key === 'ArrowRight' || event.key === 'ArrowUp') {
    next = Math.min(10, current + 1)
  } else if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') {
    next = Math.max(0, current - 1)
  } else if (event.key === 'Home') {
    next = 0
  } else if (event.key === 'End') {
    next = 10
  }
  if (next === null) return
  event.preventDefault()
  selectScore(next)
  void nextTick(() => {
    scoreButtons.value[next]?.focus()
  })
}

async function submit(decision: ReviewDecision): Promise<void> {
  if (submittingId.value !== null || recordChanged.value) return
  reloading = false
  delete failures.value[props.association.id]

  if (decision === 'release' && !canRelease.value) return

  if (decision !== 'release' && !comment.value.trim()) {
    fail('Please add a comment before submitting this decision.')
    commentRef.value?.focus()
    return
  }

  if (
    (decision === 'release_minor_edits' || decision === 'do_not_release') &&
    score.value === null
  ) {
    fail(SCORE_REQUIRED)
    return
  }

  // The reviewer may open another association or gene before the server answers
  const { id: associationId, updated_at: version, disease_name: disease } = props.association
  submittingId.value = associationId
  try {
    const timeSpentSeconds = Math.max(0, Math.round((Date.now() - openedAt) / 1000))
    const response = await reviewsApi.submitReview(associationId, {
      expected_updated_at: version,
      checks: { ...checks.value },
      score: score.value,
      decision,
      comment: comment.value.trim() || null,
      time_spent_seconds: timeSpentSeconds
    })
    draftsStore.saveReviewDraft(associationId, null)
    if (revisingId.value === associationId) revisingId.value = null
    if (unmounted) {
      // The page that would confirm it and refresh the open count is gone
      toast.success(`Your review of ${disease} was submitted.`)
      void reviewsStore.refreshOpenCount()
    } else {
      emit('submitted', response)
    }
  } catch (err: unknown) {
    const conflict = (err as { response?: { status?: number } }).response?.status === 409
    const message = conflict
      ? 'This record changed since you loaded it. Reload the record before submitting your review.'
      : getApiErrorMessage(err, 'Could not submit your review. Please try again.')
    failures.value[associationId] = { message, conflict, version }
    if (unmounted || props.association.id !== associationId) {
      toast.error(`Your review of ${disease} was not sent`, {
        description: `${message} Your input is kept.`
      })
    }
  } finally {
    submittingId.value = null
  }
}
</script>

<template>
  <aside
    id="review-panel"
    aria-label="Your review"
    class="scroll-mt-20 space-y-2.5 rounded-xl border border-border bg-card p-3.5 lg:sticky lg:top-16 lg:max-h-[calc(100vh-4.5rem)] lg:overflow-y-auto"
  >
    <div class="space-y-1">
      <div class="flex flex-wrap items-baseline justify-between gap-2">
        <h2 class="text-lg font-semibold">Your review</h2>
        <div class="flex items-center gap-2.5">
          <button
            type="button"
            :aria-expanded="showRubric"
            aria-controls="review-rubric-box"
            class="inline-flex cursor-pointer items-center gap-1 rounded-sm text-xs font-medium text-muted-foreground underline-offset-4 hover:text-foreground hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            @click="showRubric = !showRubric"
          >
            <HelpCircle class="size-3.5" aria-hidden="true" />
            Rubric
          </button>
          <a
            v-if="isPublicUrl(association.external_url)"
            :href="association.external_url"
            target="_blank"
            rel="noopener noreferrer"
            class="inline-flex items-center gap-1 rounded-sm text-xs font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          >
            Gene Curator
            <ExternalLink class="size-3" aria-hidden="true" />
            <span class="sr-only">(opens in a new tab)</span>
          </a>
        </div>
      </div>
      <p class="text-xs text-muted-foreground tabular-nums">
        Updated {{ association.updated_at.slice(0, 10) }}
      </p>
      <div
        v-if="showRubric"
        id="review-rubric-box"
        data-testid="review-rubric-box"
        class="mt-2 space-y-2 rounded-lg border border-border bg-muted/60 p-3 text-xs text-foreground"
      >
        <p class="font-semibold">Agreement bands (0–10)</p>
        <ul class="space-y-1 text-muted-foreground">
          <li>
            <strong class="font-medium text-foreground tabular-nums">0–3</strong> · Major error or
            wrong entity
          </li>
          <li>
            <strong class="font-medium text-foreground tabular-nums">4–6</strong> · Step off or
            needs correction
          </li>
          <li>
            <strong class="font-medium text-foreground tabular-nums">7–10</strong> · Agree · release
            eligible
          </li>
        </ul>
        <p class="text-muted-foreground">
          Release needs a score of 7 or more. Minor edits, Do not release, and Outside my expertise
          require a comment.
        </p>
        <RouterLink
          to="/curation/guide"
          class="inline-flex items-center gap-1 rounded-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          Full reviewer guide
        </RouterLink>
      </div>
    </div>

    <div v-if="associations && associations.length > 1" class="space-y-1">
      <p class="text-xs font-medium text-muted-foreground">Associations for this gene</p>
      <div class="flex flex-col gap-1">
        <button
          v-for="item in associations"
          :key="item.id"
          type="button"
          :aria-current="item.id === association.id ? 'true' : undefined"
          :class="[
            'flex min-h-9 w-full flex-wrap items-center justify-between gap-x-2 gap-y-1 rounded-md border px-2.5 py-1.5 text-left text-xs transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
            item.id === association.id
              ? 'border-primary bg-info-subtle text-foreground'
              : 'border-border bg-card text-foreground hover:bg-muted'
          ]"
          @click="emit('select-association', item.id)"
        >
          <span class="[overflow-wrap:anywhere]">
            <span class="block font-medium">{{ item.disease_name }}</span>
            <span class="block text-muted-foreground">
              {{ associationKind(item) }} · {{ item.evidence_strength }}
            </span>
          </span>
          <ReviewChip :record="item" />
        </button>
      </div>
    </div>

    <div
      v-if="showExistingSummary && existingReview"
      ref="closedRef"
      tabindex="-1"
      data-testid="existing-review-summary"
      class="space-y-2 rounded-lg border border-border bg-muted p-3.5 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <p class="font-semibold text-foreground">{{ DECISION_LABELS[existingReview.decision] }}</p>
      <p v-if="existingReview.score !== null" class="text-foreground">
        <strong class="tabular-nums">{{ existingReview.score }}/10</strong> ·
        {{ SCORE_ANCHORS[existingReview.score] }}
      </p>
      <p v-if="existingReview.comment" class="whitespace-pre-line text-muted-foreground">
        {{ existingReview.comment }}
      </p>
      <p class="text-xs text-muted-foreground tabular-nums">
        Submitted {{ existingReview.created_at.slice(0, 10) }}
      </p>
      <p v-if="canRevise && hasUnsentChange" class="font-medium text-foreground">
        You have an unsent change.
      </p>
      <Button
        v-if="canRevise"
        type="button"
        variant="outline"
        size="sm"
        class="mt-1 w-full"
        @click="startRevision"
      >
        <Pencil class="size-4" aria-hidden="true" />
        {{ hasUnsentChange ? 'Continue my change' : 'Change my review' }}
      </Button>
      <template v-else-if="existingReview.revision_blocked">
        <p data-testid="revision-blocked" class="text-xs text-muted-foreground">
          This review can no longer be changed: {{ existingReview.revision_blocked }}.
        </p>
        <!-- Blocked while the reviewer was changing it: let them copy the text -->
        <div v-if="comment" data-testid="unsent-comment" class="space-y-1">
          <p class="font-medium text-foreground">Your unsent comment</p>
          <p class="whitespace-pre-line [overflow-wrap:anywhere] text-muted-foreground">
            {{ comment }}
          </p>
        </div>
      </template>
      <Button v-if="nextGeneSymbol" as-child size="sm" class="mt-1 w-full">
        <RouterLink :to="`/curation/associations/${nextGeneSymbol}`">
          Next gene in batch ({{ nextGeneSymbol }})
          <ArrowRight class="size-4" aria-hidden="true" />
        </RouterLink>
      </Button>
    </div>

    <div
      v-else-if="isClosedWithoutReview"
      ref="closedRef"
      tabindex="-1"
      data-testid="closed-assignment"
      class="space-y-2 rounded-lg border border-border bg-muted p-3.5 text-sm text-muted-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <p>
        {{
          assignmentState === 'declined'
            ? 'This gene was returned to the pool as outside your expertise.'
            : assignmentState === 'withdrawn'
              ? 'This gene is no longer assigned to you.'
              : 'This assignment is complete.'
        }}
      </p>
      <!-- Closed by someone else while the reviewer was writing: let them copy the text -->
      <div v-if="comment" data-testid="unsent-comment" class="space-y-1">
        <p class="font-medium text-foreground">Your unsent comment</p>
        <p class="whitespace-pre-line [overflow-wrap:anywhere]">{{ comment }}</p>
      </div>
    </div>

    <template v-else>
      <div
        v-if="isRevising && existingReview"
        ref="revisionRef"
        tabindex="-1"
        data-testid="revision-notice"
        class="flex items-center justify-between gap-2 rounded-lg border border-border bg-muted px-3 py-2 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <p>
          You are changing your submitted review ({{ DECISION_LABELS[existingReview.decision]
          }}{{ existingReview.score === null ? '' : `, ${existingReview.score}/10` }}). It stays in
          force until you submit again.
        </p>
        <Button
          type="button"
          variant="outline"
          size="sm"
          :disabled="locked"
          @click="cancelRevision"
        >
          Cancel
        </Button>
        <AlertDialog v-model:open="confirmingDiscard">
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Discard your changes?</AlertDialogTitle>
              <AlertDialogDescription>
                Your submitted review stays as it is.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Keep editing</AlertDialogCancel>
              <AlertDialogAction
                :class="buttonVariants({ variant: 'destructive' })"
                @click="discardRevision"
              >
                Discard changes
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </div>
      <fieldset class="m-0 space-y-1.5 border-0 p-0">
        <legend class="sr-only">Checks</legend>
        <div class="flex items-center justify-between gap-2">
          <span aria-hidden="true" class="text-sm font-semibold">Checks</span>
          <button
            ref="checkAllRef"
            type="button"
            class="cursor-pointer rounded-sm text-xs font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="locked || recordChanged"
            @click="toggleAllChecks"
          >
            {{ allChecked ? 'Clear' : 'Check all 6' }}
          </button>
        </div>
        <div
          v-for="item in REVIEW_CHECK_ITEMS"
          :key="item.key"
          class="flex min-h-5 items-start justify-between gap-1.5"
        >
          <label class="flex flex-1 cursor-pointer items-start gap-2 text-[13px] leading-snug">
            <input
              type="checkbox"
              :checked="checks[item.key]"
              :disabled="locked || recordChanged"
              class="mt-0.5 size-4 shrink-0 cursor-pointer rounded-xs accent-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              @change="setCheck(item.key, $event)"
            />
            <span>{{ item.label }}</span>
          </label>
          <Tooltip>
            <TooltipTrigger as-child>
              <button
                type="button"
                :aria-label="`Help: ${item.label}`"
                class="-mt-0.5 inline-flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-sm text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              >
                <HelpCircle class="size-3.5" aria-hidden="true" />
              </button>
            </TooltipTrigger>
            <TooltipContent class="max-w-xs">{{ item.help }}</TooltipContent>
          </Tooltip>
        </div>
      </fieldset>

      <fieldset class="m-0 space-y-2 border-0 p-0">
        <legend class="sr-only">Agreement with the AI record</legend>
        <div class="flex items-baseline justify-between gap-2">
          <span aria-hidden="true" class="text-sm font-semibold">Agreement with the AI record</span>
          <span class="text-xs font-medium text-primary tabular-nums">7+ release</span>
        </div>
        <div
          role="radiogroup"
          aria-label="Agreement from 0 to 10"
          class="grid grid-cols-6 gap-1.5 sm:grid-cols-11 sm:gap-1"
        >
          <button
            v-for="n in SCORES"
            :key="n"
            :ref="el => setScoreButtonRef(el, n)"
            type="button"
            role="radio"
            :aria-checked="score === n ? 'true' : 'false'"
            :tabindex="score === n || (score === null && n === 0) ? 0 : -1"
            :class="[
              'h-10 rounded-md border text-sm font-medium tabular-nums transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none sm:h-9',
              score === n
                ? 'border-primary bg-primary text-primary-foreground'
                : n >= 7
                  ? 'border-primary/40 bg-primary/5 text-foreground ring-1 ring-primary/20 hover:bg-primary/15'
                  : 'border-input bg-card text-foreground hover:bg-muted'
            ]"
            :disabled="locked"
            @click="selectScore(n)"
            @keydown="onScoreKeydown($event, n)"
          >
            {{ n }}
          </button>
        </div>
        <div class="flex justify-between text-xs text-muted-foreground">
          <span>0 wrong entity</span>
          <span>10 fully agree</span>
        </div>
        <p v-if="score !== null" class="text-sm" aria-live="polite">
          <strong class="tabular-nums">{{ score }}/10</strong> · {{ SCORE_ANCHORS[score] }}
        </p>
        <p v-else class="text-sm text-muted-foreground">Select a score from 0 to 10</p>
      </fieldset>

      <div class="space-y-1.5">
        <label for="review-comment" class="block text-sm font-semibold">Comment</label>
        <div class="flex flex-wrap gap-1.5" role="group" aria-label="Quick comment templates">
          <button
            v-for="tpl in QUICK_COMMENT_TEMPLATES"
            :key="tpl"
            type="button"
            class="cursor-pointer rounded-full border border-border bg-muted/60 px-2.5 py-0.5 text-xs text-muted-foreground transition-colors hover:border-primary/40 hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="locked"
            @click="insertTemplate(tpl)"
          >
            {{ tpl }}
          </button>
        </div>
        <textarea
          id="review-comment"
          ref="commentRef"
          v-model="comment"
          rows="3"
          :disabled="locked"
          placeholder="Name the evidence row or sentence you mean"
          class="w-full rounded-md border border-input bg-card px-3 py-2 text-sm text-foreground outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50"
        />
        <p class="text-xs text-muted-foreground">
          Anything but Release needs a comment. Do not release marks the record as under expert
          discussion. You can change your review after you submit it.
        </p>
      </div>

      <div
        data-testid="review-decision-footer"
        class="sticky bottom-0 z-10 -mx-3.5 -mb-3.5 mt-2 space-y-1.5 border-t border-border bg-card/95 px-3.5 py-2.5 backdrop-blur-xs"
      >
        <div
          v-if="recordChanged"
          ref="noticeRef"
          role="status"
          tabindex="-1"
          data-testid="record-changed-notice"
          class="space-y-2 rounded-md border border-warning/40 bg-warning-subtle px-3 py-2 text-sm text-warning outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <p>
            This record changed after you started your review. Your score and comment are kept. Your
            checks are cleared: read the updated record and check it again.
          </p>
          <Button type="button" variant="outline" size="sm" @click="acknowledgeChange">
            I have seen the change
          </Button>
        </div>
        <div
          v-if="shownFailure"
          role="alert"
          class="space-y-2 rounded-md border border-danger/40 bg-danger-subtle px-3 py-2 text-sm text-danger"
        >
          <p>{{ shownFailure.message }}</p>
          <Button
            v-if="shownFailure.conflict"
            type="button"
            variant="outline"
            size="sm"
            @click="reload"
          >
            Reload record
          </Button>
        </div>

        <p data-testid="review-privacy-credit" class="text-xs leading-snug text-muted-foreground">
          Score &amp; comments stay internal · Public credit:
          <span class="font-medium text-foreground">{{ publicCreditLabel }}</span>
          ·
          <RouterLink
            to="/profile"
            class="rounded-sm underline underline-offset-4 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          >
            Change
          </RouterLink>
        </p>

        <h3 class="sr-only">Decision</h3>
        <div class="space-y-1.5">
          <Button
            type="button"
            class="min-h-11 w-full lg:min-h-9"
            :disabled="!canRelease || decisionsDisabled"
            @click="submit('release')"
          >
            <CircleCheck class="size-4" aria-hidden="true" />
            {{ canRelease ? 'Release' : 'Release (needs 7 or more)' }}
          </Button>
          <Button
            type="button"
            variant="outline"
            class="min-h-11 w-full lg:min-h-9"
            :disabled="decisionsDisabled"
            @click="submit('release_minor_edits')"
          >
            Release after minor edits
          </Button>
          <Button
            type="button"
            variant="outline"
            class="min-h-11 w-full border-warning/40 text-warning hover:bg-warning-subtle hover:text-warning lg:min-h-9"
            :disabled="decisionsDisabled"
            @click="submit('do_not_release')"
          >
            <MessageSquare class="size-4" aria-hidden="true" />
            Do not release: discuss
          </Button>
          <button
            v-if="!isRevising"
            type="button"
            class="min-h-10 w-full cursor-pointer rounded-md text-xs text-muted-foreground underline underline-offset-4 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50 lg:min-h-7"
            :disabled="decisionsDisabled"
            @click="submit('outside_expertise')"
          >
            Outside my expertise
          </button>
        </div>
      </div>
    </template>
  </aside>
</template>
