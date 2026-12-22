<script setup lang="ts">
/** Internal threaded review discussion anchored to a curated association or evidence row. */
import { computed, nextTick, ref, watch } from 'vue'
import {
  Check,
  CheckCircle2,
  CloudCheck,
  Lock,
  MessageSquare,
  Pencil,
  Reply,
  RotateCcw,
  X
} from 'lucide-vue-next'
import { toast } from 'vue-sonner'
import {
  QUICK_COMMENT_TEMPLATES,
  reviewsApi,
  type ReviewCommentItem,
  type ReviewCommentStatus
} from '@/api/reviews'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { useReviewDraftsStore } from '@/stores/reviewDrafts'
import { getApiErrorMessage } from '@/utils/apiError'

const props = withDefaults(
  defineProps<{
    associationId: number
    associationLabel?: string
    selectedAnchor?: string | null
    /** Changes when the page reloads the record; the discussion is then fetched again */
    reloadKey?: number
  }>(),
  {
    associationLabel: undefined,
    selectedAnchor: null,
    reloadKey: 0
  }
)

const emit = defineEmits<{
  'clear-anchor': []
}>()

const ANCHOR_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: '', label: 'General' },
  { value: 'entity', label: 'Entity & MONDO' },
  { value: 'lumping_splitting', label: 'Lumping & splitting' },
  { value: 'evidence', label: 'Evidence rows' },
  { value: 'classification', label: 'Classification' },
  { value: 'kidney_phenotype', label: 'Kidney phenotype' },
  { value: 'synopsis', label: 'Synopsis' }
]

const ANCHOR_LABELS: Record<string, string> = {
  entity: 'Entity & MONDO',
  lumping_splitting: 'Lumping & splitting',
  evidence: 'Evidence rows',
  classification: 'Classification',
  kidney_phenotype: 'Kidney phenotype',
  synopsis: 'Synopsis',
  score_trace: 'Point breakdown'
}

const ROW_ANCHOR_LABELS: Record<string, string> = {
  'genetic.probands': 'Probands',
  'genetic.segregation': 'Segregation',
  'genetic.cohort': 'Cohort',
  'association.studies': 'Association studies',
  'experimental.models': 'Models',
  'experimental.functional': 'Functional',
  contradictory_evidence: 'Contradictory evidence'
}

const comments = ref<ReviewCommentItem[]>([])
const loading = ref(false)
const filter = ref<'all' | 'open'>('all')
const errorMessage = ref<string | null>(null)
const loadFailed = ref(false)

// Drafts are kept per association (new note) and per comment (reply, edit), never carried over
const draftsStore = useReviewDraftsStore()
const newNoteKey = computed(() => `association:${props.associationId}`)
const noteDraft = computed(() => draftsStore.commentDraft(newNoteKey.value))
const isPreset = (anchor: string) => ANCHOR_OPTIONS.some(o => o.value === anchor)
/** An evidence row is kept with the text about it, not on its own */
function saveNote(body: string, anchor: string): void {
  draftsStore.saveCommentDraft(newNoteKey.value, {
    body,
    anchor: body || isPreset(anchor) ? anchor : ''
  })
}
const newBody = computed({
  get: () => noteDraft.value.body,
  set: body => saveNote(body, props.selectedAnchor ?? noteDraft.value.anchor)
})
const presetAnchor = computed({
  get: () => noteDraft.value.anchor,
  set: anchor => saveNote(newBody.value, anchor)
})
/** Anchor shown as a pill: the row just clicked, or the one the kept draft is about */
const pinnedAnchor = computed(
  () => props.selectedAnchor ?? (isPreset(noteDraft.value.anchor) ? null : noteDraft.value.anchor)
)
function clearPinnedAnchor(): void {
  saveNote(newBody.value, '')
  emit('clear-anchor')
}
const postingNew = ref(false)
const composerRef = ref<{ focus: () => void } | null>(null)

const replyingToId = ref<number | null>(null)
const replyKey = (rootId: number) => `reply:${rootId}`
const replyBody = computed({
  get: () =>
    replyingToId.value === null ? '' : draftsStore.commentDraft(replyKey(replyingToId.value)).body,
  set: body => {
    if (replyingToId.value !== null)
      draftsStore.saveCommentDraft(replyKey(replyingToId.value), { body, anchor: '' })
  }
})
const postingReply = ref(false)

const editingId = ref<number | null>(null)
const editKey = (commentId: number) => `edit:${commentId}`
const editText = ref('')
const editBody = computed({
  get: () => editText.value,
  set: body => {
    editText.value = body
    if (editingId.value !== null)
      draftsStore.saveCommentDraft(editKey(editingId.value), { body, anchor: '' })
  }
})
const savingEditId = ref<number | null>(null)

const togglingStatusId = ref<number | null>(null)

let loadSeq = 0

async function loadComments(associationId: number): Promise<void> {
  if (typeof reviewsApi.listComments !== 'function') {
    comments.value = []
    return
  }
  const seq = ++loadSeq
  loading.value = true
  loadFailed.value = false
  errorMessage.value = null
  try {
    const items = await reviewsApi.listComments(associationId)
    if (seq !== loadSeq) return
    comments.value = items
  } catch (err: unknown) {
    if (seq !== loadSeq) return
    loadFailed.value = true
    errorMessage.value = getApiErrorMessage(err, 'Could not load internal review comments.')
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

watch(
  () => props.associationId,
  id => {
    comments.value = []
    replyingToId.value = null
    editingId.value = null
    editText.value = ''
    void loadComments(id)
  },
  { immediate: true }
)

watch(
  () => props.reloadKey,
  () => void loadComments(props.associationId)
)

watch(
  () => [props.associationId, props.selectedAnchor] as const,
  ([, anchor]) => {
    // A row clicked for a note that is already written
    if (anchor && newBody.value) saveNote(newBody.value, anchor)
  }
)

watch(
  () => props.selectedAnchor,
  anchor => {
    if (anchor) {
      void nextTick(() => composerRef.value?.focus())
    }
  }
)

interface CommentThread {
  root: ReviewCommentItem
  replies: ReviewCommentItem[]
}

const threads = computed<CommentThread[]>(() => {
  const ids = new Set(comments.value.map(c => c.id))
  const byParent = new Map<number, ReviewCommentItem[]>()
  const roots: ReviewCommentItem[] = []

  for (const item of comments.value) {
    if (item.parent_id !== null && ids.has(item.parent_id)) {
      const list = byParent.get(item.parent_id) ?? []
      list.push(item)
      byParent.set(item.parent_id, list)
    } else {
      roots.push(item)
    }
  }

  return roots.map(root => ({
    root,
    replies: byParent.get(root.id) ?? []
  }))
})

const visibleThreads = computed<CommentThread[]>(() => {
  if (filter.value === 'all') return threads.value
  return threads.value.filter(t => t.root.status === 'open')
})

const openCount = computed(() => threads.value.filter(t => t.root.status === 'open').length)
const resolvedCount = computed(() => threads.value.filter(t => t.root.status === 'resolved').length)

function formatRole(role: string): string {
  if (!role) return ''
  return role.charAt(0).toUpperCase() + role.slice(1)
}

function formatAnchor(path: string): { label: string; mono: boolean } {
  const mapped = ANCHOR_LABELS[path]
  if (mapped) return { label: mapped, mono: false }
  const rowMatch = /^([a-z0-9_]+(?:\.[a-z0-9_]+)*)\[(\d+)\]$/i.exec(path)
  if (rowMatch) {
    const sectionLabel = ROW_ANCHOR_LABELS[rowMatch[1]!]
    if (sectionLabel) {
      const rowNumber = Number.parseInt(rowMatch[2]!, 10) + 1
      return { label: `${sectionLabel} · row ${rowNumber}`, mono: false }
    }
  }
  return { label: path, mono: true }
}

function formatTimestamp(iso: string): string {
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return iso
  const diffSec = Math.floor((Date.now() - ts) / 1000)
  if (diffSec < 60 && diffSec >= 0) return 'just now'
  if (diffSec < 3600 && diffSec >= 0) return `${Math.floor(diffSec / 60)}m ago`
  if (diffSec < 86400 && diffSec >= 0) return `${Math.floor(diffSec / 3600)}h ago`
  if (diffSec < 7 * 86400 && diffSec >= 0) return `${Math.floor(diffSec / 86400)}d ago`
  return iso.slice(0, 10)
}

function replaceComment(updated: ReviewCommentItem): void {
  const idx = comments.value.findIndex(c => c.id === updated.id)
  if (idx !== -1) {
    comments.value[idx] = updated
  }
}

function insertTemplate(template: string): void {
  newBody.value = newBody.value.trim() ? `${newBody.value.trimEnd()}\n${template}` : template
  composerRef.value?.focus()
}

/** Show a created or updated comment, unless the reader has moved on to another association */
function showSaved(associationId: number, saved: ReviewCommentItem): void {
  if (associationId !== props.associationId) return
  if (comments.value.some(c => c.id === saved.id)) replaceComment(saved)
  else comments.value.push(saved)
  // A list request already under way may predate the change, and a failed one left gaps
  if (loading.value || loadFailed.value) void loadComments(associationId)
}

/** A failure belongs to its own association; elsewhere it is a toast that says what failed */
function showFailure(associationId: number, title: string, message: string): void {
  if (associationId === props.associationId) errorMessage.value = message
  else toast.error(title, { description: message })
}

/** Drop a sent draft, but keep it if the author went on writing meanwhile */
function clearSentDraft(key: string, sentBody: string): void {
  if (draftsStore.commentDraft(key).body.trim() === sentBody) {
    draftsStore.saveCommentDraft(key, null)
  }
}

async function submitNewComment(): Promise<void> {
  const body = newBody.value.trim()
  if (!body || postingNew.value) return
  const { associationId, selectedAnchor } = props
  const key = newNoteKey.value
  const { anchor } = noteDraft.value
  postingNew.value = true
  errorMessage.value = null
  try {
    const created = await reviewsApi.createComment(associationId, {
      body,
      anchor_path: selectedAnchor || anchor || null
    })
    clearSentDraft(key, body)
    // The chosen section stays for the next note
    if (associationId === props.associationId && !newBody.value && !selectedAnchor)
      saveNote('', anchor)
    showSaved(associationId, created)
    if (
      selectedAnchor &&
      associationId === props.associationId &&
      selectedAnchor === props.selectedAnchor
    ) {
      emit('clear-anchor')
    }
  } catch (err: unknown) {
    showFailure(
      associationId,
      'Your comment was not posted. The text is kept.',
      getApiErrorMessage(err, 'Could not post comment. Please try again.')
    )
  } finally {
    postingNew.value = false
  }
}

function openReply(rootId: number): void {
  editingId.value = null
  replyingToId.value = rootId
  errorMessage.value = null
}

function cancelReply(): void {
  replyBody.value = ''
  replyingToId.value = null
}

async function submitReply(parentId: number): Promise<void> {
  const body = replyBody.value.trim()
  if (!body || postingReply.value) return
  const { associationId } = props
  postingReply.value = true
  errorMessage.value = null
  try {
    const created = await reviewsApi.createComment(associationId, {
      body,
      parent_id: parentId
    })
    clearSentDraft(replyKey(parentId), body)
    showSaved(associationId, created)
    if (replyingToId.value === parentId && !replyBody.value) replyingToId.value = null
  } catch (err: unknown) {
    showFailure(
      associationId,
      'Your reply was not posted. The text is kept.',
      getApiErrorMessage(err, 'Could not post reply. Please try again.')
    )
  } finally {
    postingReply.value = false
  }
}

function startEdit(comment: ReviewCommentItem): void {
  replyingToId.value = null
  editingId.value = comment.id
  editText.value = draftsStore.commentDraft(editKey(comment.id)).body || comment.body
  errorMessage.value = null
}

function cancelEdit(): void {
  editBody.value = ''
  editingId.value = null
}

async function saveEdit(commentId: number): Promise<void> {
  const body = editBody.value.trim()
  if (!body || savingEditId.value !== null) return
  const { associationId } = props
  savingEditId.value = commentId
  errorMessage.value = null
  try {
    const updated = await reviewsApi.updateComment(commentId, { body })
    clearSentDraft(editKey(commentId), body)
    showSaved(associationId, updated)
    // The author may have opened another comment, or gone on writing, meanwhile
    if (editingId.value === commentId && editBody.value.trim() === body) cancelEdit()
  } catch (err: unknown) {
    showFailure(
      associationId,
      'Your edit was not saved. The text is kept.',
      getApiErrorMessage(err, 'Could not update comment. Please try again.')
    )
  } finally {
    savingEditId.value = null
  }
}

async function toggleStatus(comment: ReviewCommentItem): Promise<void> {
  if (togglingStatusId.value !== null) return
  const nextStatus: ReviewCommentStatus = comment.status === 'open' ? 'resolved' : 'open'
  const { associationId } = props
  togglingStatusId.value = comment.id
  errorMessage.value = null
  try {
    const updated = await reviewsApi.updateComment(comment.id, { status: nextStatus })
    showSaved(associationId, updated)
  } catch (err: unknown) {
    showFailure(
      associationId,
      `The comment was not ${nextStatus === 'resolved' ? 'resolved' : 'reopened'}`,
      getApiErrorMessage(err, 'Could not update comment status. Please try again.')
    )
  } finally {
    togglingStatusId.value = null
  }
}
</script>

<template>
  <Card data-testid="review-comments-card" class="gap-4">
    <CardHeader class="space-y-2 pb-0">
      <div class="flex flex-wrap items-start justify-between gap-2">
        <div class="space-y-1">
          <div class="flex flex-wrap items-center gap-2">
            <CardTitle tag="h3" class="inline-flex items-center gap-1.5 text-base">
              <MessageSquare class="size-4 text-muted-foreground" aria-hidden="true" />
              Internal review discussion
            </CardTitle>
            <Badge
              variant="secondary"
              class="gap-1 text-muted-foreground"
              title="Internal comments are visible only to curators, reviewers, and admins and are never published."
            >
              <Lock class="size-3" aria-hidden="true" />
              Internal only
            </Badge>
            <Badge variant="outline" class="tabular-nums text-muted-foreground">
              {{ openCount }} open · {{ resolvedCount }} resolved
            </Badge>
          </div>
          <p v-if="associationLabel" class="text-xs text-muted-foreground">
            {{ associationLabel }}
          </p>
        </div>

        <div
          role="group"
          aria-label="Filter comments"
          class="inline-flex items-center rounded-md border border-border bg-muted p-0.5 text-xs"
        >
          <button
            type="button"
            :aria-pressed="filter === 'all'"
            :class="[
              'rounded-sm px-2.5 py-1 font-medium transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
              filter === 'all'
                ? 'bg-card text-foreground shadow-xs'
                : 'text-muted-foreground hover:text-foreground'
            ]"
            @click="filter = 'all'"
          >
            All
          </button>
          <button
            type="button"
            :aria-pressed="filter === 'open'"
            :class="[
              'rounded-sm px-2.5 py-1 font-medium transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
              filter === 'open'
                ? 'bg-card text-foreground shadow-xs'
                : 'text-muted-foreground hover:text-foreground'
            ]"
            @click="filter = 'open'"
          >
            Open
          </button>
        </div>
      </div>
    </CardHeader>

    <CardContent class="space-y-4 text-sm">
      <div
        v-if="errorMessage"
        role="alert"
        class="rounded-md border border-danger/40 bg-danger-subtle px-3 py-2 text-xs text-danger"
      >
        {{ errorMessage }}
      </div>

      <p v-if="loading && !comments.length" class="text-xs text-muted-foreground">
        Loading internal comments…
      </p>

      <p
        v-else-if="!visibleThreads.length && !loadFailed"
        class="rounded-md border border-dashed border-border bg-muted/40 px-3 py-4 text-center text-xs text-muted-foreground"
      >
        {{
          comments.length
            ? 'No open comments for this association.'
            : 'No internal comments yet. Click any evidence row or write a note below.'
        }}
      </p>

      <ol v-else class="space-y-4">
        <li
          v-for="thread in visibleThreads"
          :key="thread.root.id"
          :data-testid="`comment-thread-${thread.root.id}`"
          class="space-y-2.5 rounded-lg border border-border bg-card p-3"
        >
          <!-- Root comment -->
          <div class="space-y-1.5">
            <div class="flex flex-wrap items-center gap-1.5 text-xs">
              <span class="font-medium text-foreground">{{ thread.root.author_name }}</span>
              <Badge variant="outline" class="text-muted-foreground">
                {{ formatRole(thread.root.author_role) }}
              </Badge>
              <time
                :datetime="thread.root.created_at"
                :title="thread.root.created_at"
                class="text-muted-foreground tabular-nums"
              >
                {{ formatTimestamp(thread.root.created_at) }}
              </time>
              <Badge
                v-if="thread.root.anchor_path"
                variant="secondary"
                :title="thread.root.anchor_path"
                :class="[
                  'text-foreground',
                  formatAnchor(thread.root.anchor_path).mono ? 'font-mono' : ''
                ]"
              >
                {{ formatAnchor(thread.root.anchor_path).label }}
              </Badge>
              <Badge
                variant="outline"
                :class="
                  thread.root.status === 'resolved'
                    ? 'border-success/30 bg-success-subtle text-success'
                    : 'border-warning/30 bg-warning-subtle text-warning'
                "
              >
                {{ thread.root.status === 'resolved' ? 'Resolved' : 'Open' }}
              </Badge>
              <span
                v-if="thread.root.external_comment_id"
                class="inline-flex items-center gap-1 text-muted-foreground"
              >
                <CloudCheck class="size-3.5" aria-hidden="true" />
                Synced to Gene Curator
              </span>
            </div>

            <div v-if="editingId === thread.root.id" class="space-y-2 pt-1">
              <textarea
                v-model="editBody"
                rows="3"
                aria-label="Edit comment"
                class="w-full rounded-md border border-input bg-card px-3 py-2 text-sm text-foreground outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50"
                @keydown.meta.enter.prevent="saveEdit(thread.root.id)"
                @keydown.ctrl.enter.prevent="saveEdit(thread.root.id)"
              />
              <div class="flex items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  :disabled="!editBody.trim() || savingEditId === thread.root.id"
                  @click="saveEdit(thread.root.id)"
                >
                  <Check class="size-3.5" aria-hidden="true" />
                  Save
                </Button>
                <Button type="button" variant="ghost" size="sm" @click="cancelEdit">Cancel</Button>
              </div>
            </div>

            <p v-else class="whitespace-pre-line text-foreground [overflow-wrap:anywhere]">
              {{ thread.root.body }}
            </p>

            <div
              v-if="editingId !== thread.root.id"
              class="flex flex-wrap items-center gap-1 pt-0.5"
            >
              <Button
                type="button"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
                @click="openReply(thread.root.id)"
              >
                <Reply class="size-3.5" aria-hidden="true" />
                Reply
              </Button>
              <Button
                v-if="thread.root.can_edit"
                type="button"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
                @click="startEdit(thread.root)"
              >
                <Pencil class="size-3.5" aria-hidden="true" />
                Edit
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
                :disabled="togglingStatusId === thread.root.id"
                @click="toggleStatus(thread.root)"
              >
                <CheckCircle2
                  v-if="thread.root.status === 'open'"
                  class="size-3.5"
                  aria-hidden="true"
                />
                <RotateCcw v-else class="size-3.5" aria-hidden="true" />
                {{ thread.root.status === 'open' ? 'Resolve' : 'Reopen' }}
              </Button>
            </div>
          </div>

          <!-- Nested replies -->
          <ol v-if="thread.replies.length" class="space-y-2.5 border-l-2 border-border pl-3">
            <li
              v-for="reply in thread.replies"
              :key="reply.id"
              :data-testid="`comment-reply-${reply.id}`"
              class="space-y-1.5"
            >
              <div class="flex flex-wrap items-center gap-1.5 text-xs">
                <span class="font-medium text-foreground">{{ reply.author_name }}</span>
                <Badge variant="outline" class="text-muted-foreground">
                  {{ formatRole(reply.author_role) }}
                </Badge>
                <time
                  :datetime="reply.created_at"
                  :title="reply.created_at"
                  class="text-muted-foreground tabular-nums"
                >
                  {{ formatTimestamp(reply.created_at) }}
                </time>
                <span
                  v-if="reply.external_comment_id"
                  class="inline-flex items-center gap-1 text-muted-foreground"
                >
                  <CloudCheck class="size-3.5" aria-hidden="true" />
                  Synced to Gene Curator
                </span>
              </div>

              <div v-if="editingId === reply.id" class="space-y-2 pt-1">
                <textarea
                  v-model="editBody"
                  rows="2"
                  aria-label="Edit reply"
                  class="w-full rounded-md border border-input bg-card px-3 py-2 text-sm text-foreground outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50"
                  @keydown.meta.enter.prevent="saveEdit(reply.id)"
                  @keydown.ctrl.enter.prevent="saveEdit(reply.id)"
                />
                <div class="flex items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    :disabled="!editBody.trim() || savingEditId === reply.id"
                    @click="saveEdit(reply.id)"
                  >
                    <Check class="size-3.5" aria-hidden="true" />
                    Save
                  </Button>
                  <Button type="button" variant="ghost" size="sm" @click="cancelEdit"
                    >Cancel</Button
                  >
                </div>
              </div>

              <p v-else class="whitespace-pre-line text-foreground [overflow-wrap:anywhere]">
                {{ reply.body }}
              </p>

              <div
                v-if="editingId !== reply.id && reply.can_edit"
                class="flex flex-wrap items-center gap-1"
              >
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
                  @click="startEdit(reply)"
                >
                  <Pencil class="size-3.5" aria-hidden="true" />
                  Edit
                </Button>
              </div>
            </li>
          </ol>

          <!-- Inline reply composer -->
          <div
            v-if="replyingToId === thread.root.id"
            class="space-y-2 border-l-2 border-border pl-3 pt-1"
          >
            <textarea
              v-model="replyBody"
              rows="2"
              aria-label="Reply to comment"
              placeholder="Write a reply..."
              class="w-full rounded-md border border-input bg-card px-3 py-2 text-sm text-foreground outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50"
              @keydown.meta.enter.prevent="submitReply(thread.root.id)"
              @keydown.ctrl.enter.prevent="submitReply(thread.root.id)"
            />
            <div class="flex items-center gap-2">
              <Button
                type="button"
                size="sm"
                :disabled="!replyBody.trim() || postingReply"
                @click="submitReply(thread.root.id)"
              >
                Post reply
              </Button>
              <Button type="button" variant="ghost" size="sm" @click="cancelReply">Cancel</Button>
            </div>
          </div>
        </li>
      </ol>

      <!-- Bottom new-comment composer -->
      <form class="space-y-2.5 border-t border-border pt-3" @submit.prevent="submitNewComment">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <template v-if="pinnedAnchor">
            <span
              data-testid="selected-anchor-pill"
              class="inline-flex items-center gap-1.5 rounded-full border border-info/30 bg-info-subtle px-2.5 py-0.5 text-xs font-medium text-info"
            >
              <span>
                Anchored to:
                <span
                  :title="pinnedAnchor"
                  :class="formatAnchor(pinnedAnchor).mono ? 'font-mono' : ''"
                >
                  {{ formatAnchor(pinnedAnchor).label }}
                </span>
              </span>
              <button
                type="button"
                aria-label="Clear anchor"
                class="rounded-full p-0.5 hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                @click="clearPinnedAnchor"
              >
                <X class="size-3" aria-hidden="true" />
              </button>
            </span>
          </template>
          <template v-else>
            <label for="review-comment-anchor" class="font-medium text-muted-foreground">
              Anchor
            </label>
            <select
              id="review-comment-anchor"
              v-model="presetAnchor"
              class="h-8 rounded-md border border-input bg-card px-2 text-xs text-foreground outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50"
            >
              <option v-for="opt in ANCHOR_OPTIONS" :key="opt.value" :value="opt.value">
                {{ opt.label }}
              </option>
            </select>
          </template>
        </div>

        <div class="flex flex-wrap gap-1.5" role="group" aria-label="Quick comment templates">
          <button
            v-for="tpl in QUICK_COMMENT_TEMPLATES"
            :key="tpl"
            type="button"
            class="cursor-pointer rounded-full border border-border bg-muted/60 px-2.5 py-0.5 text-xs text-muted-foreground transition-colors hover:border-primary/40 hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            @click="insertTemplate(tpl)"
          >
            {{ tpl }}
          </button>
        </div>

        <textarea
          ref="composerRef"
          v-model="newBody"
          rows="3"
          aria-label="New internal review comment"
          placeholder="Add an internal note or question for curators and reviewers..."
          class="w-full rounded-md border border-input bg-card px-3 py-2 text-sm text-foreground outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50"
          @keydown.meta.enter.prevent="submitNewComment"
          @keydown.ctrl.enter.prevent="submitNewComment"
        />

        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="text-xs text-muted-foreground">
            Visible to curators and reviewers only · never shown publicly
          </p>
          <Button type="submit" size="sm" :disabled="!newBody.trim() || postingNew">
            Post comment
          </Button>
        </div>
      </form>
    </CardContent>
  </Card>
</template>
