/**
 * Unsent expert-review input (checks, score, comment, discussion notes), one draft per association.
 *
 * Kept outside the components so it survives page refreshes, navigation and reloads. Review content
 * is confidential, so it stays in this tab's sessionStorage, belongs to one user, and is removed
 * when that user signs out.
 */

import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import { REVIEW_CHECK_ITEMS, type ReviewChecks } from '@/api/reviews'
import { useAuthStore } from './auth'

const STORAGE_KEY = 'kgdb-review-drafts'

export interface ReviewDraft {
  checks: ReviewChecks
  score: number | null
  comment: string
  /** updated_at of the record version the draft was started on */
  recordVersion: string
}

export interface CommentDraft {
  body: string
  /** Preset section the note refers to; empty for a general note */
  anchor: string
}

interface DraftSnapshot {
  userId: number | null
  reviews: Record<string, ReviewDraft>
  /** By "association:<id>" (new note) or "reply:<comment id>" */
  comments: Record<string, CommentDraft>
}

export const emptyChecks = (): ReviewChecks => ({
  entity: false,
  lumping_splitting: false,
  evidence: false,
  classification: false,
  kidney_phenotype: false,
  summary: false
})

const emptySnapshot = (userId: number | null = null): DraftSnapshot => ({
  userId,
  reviews: {},
  comments: {}
})

const hasInput = (draft: ReviewDraft): boolean =>
  draft.score !== null ||
  draft.comment.length > 0 ||
  REVIEW_CHECK_ITEMS.some(item => draft.checks[item.key])

function readStorage(userId: number): DraftSnapshot {
  if (typeof window === 'undefined') return emptySnapshot(userId)
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY)
    const parsed = raw ? (JSON.parse(raw) as Partial<DraftSnapshot> | null) : null
    if (parsed?.userId === userId) {
      return { userId, reviews: parsed.reviews ?? {}, comments: parsed.comments ?? {} }
    }
    // Another user's drafts never outlive a change of account
    window.sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    // Unreadable storage counts as no drafts
  }
  return emptySnapshot(userId)
}

function writeStorage(snapshot: DraftSnapshot): void {
  if (typeof window === 'undefined') return
  try {
    const drafts = Object.keys(snapshot.reviews).length + Object.keys(snapshot.comments).length
    if (snapshot.userId !== null && drafts) {
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(snapshot))
    } else {
      window.sessionStorage.removeItem(STORAGE_KEY)
    }
  } catch {
    // Private mode or quota: the drafts still live in memory
  }
}

export const useReviewDraftsStore = defineStore('reviewDrafts', () => {
  const auth = useAuthStore()
  const snapshot = ref<DraftSnapshot>(emptySnapshot())

  function clear(): void {
    snapshot.value = emptySnapshot()
    writeStorage(snapshot.value)
  }

  // Sync, so a sign-out clears the drafts before the page is replaced
  watch(
    () => auth.user?.id,
    (id, previous) => {
      if (id) snapshot.value = readStorage(id)
      else if (previous) clear()
    },
    { immediate: true, flush: 'sync' }
  )
  // Nobody is signed in once the session check is done: drop what an ended session left behind
  void auth.initReady.then(() => {
    if (!auth.user) clear()
  })

  const reviewDraft = (associationId: number): ReviewDraft | null =>
    snapshot.value.reviews[associationId] ?? null

  /** null, or a draft without any input, removes it */
  function saveReviewDraft(associationId: number, draft: ReviewDraft | null): void {
    if (draft && hasInput(draft)) snapshot.value.reviews[associationId] = draft
    else delete snapshot.value.reviews[associationId]
    writeStorage(snapshot.value)
  }

  const commentDraft = (key: string): CommentDraft =>
    snapshot.value.comments[key] ?? { body: '', anchor: '' }

  function saveCommentDraft(key: string, draft: CommentDraft | null): void {
    if (draft?.body || draft?.anchor) snapshot.value.comments[key] = draft
    else delete snapshot.value.comments[key]
    writeStorage(snapshot.value)
  }

  return { reviewDraft, saveReviewDraft, commentDraft, saveCommentDraft, clear }
})
