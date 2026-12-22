/**
 * Unsent expert-review input (checks, score, comment, discussion notes), one draft per association.
 *
 * Kept outside the components so it survives page refreshes, navigation and reloads. Review content
 * is confidential, so it stays in this tab's sessionStorage, belongs to one user, and is removed
 * when that user signs out, in this tab or another. A session that expires or cannot be checked
 * (API outage) is not a sign-out: the drafts wait in storage until the same user is back.
 */

import { defineStore } from 'pinia'
import { onScopeDispose, ref, watch } from 'vue'
import { REVIEW_CHECK_ITEMS, type ReviewChecks } from '@/api/reviews'
import { useAuthStore } from './auth'

const STORAGE_KEY = 'kgdb-review-drafts'
/** localStorage time of the last explicit sign-out; the auth store also fires the event below */
const SIGNED_OUT_KEY = 'kgdb-signed-out'
const SIGNED_OUT_EVENT = 'auth:signed-out'

export interface ReviewDraft {
  checks: ReviewChecks
  score: number | null
  comment: string
  /** updated_at of the record version the draft was started on */
  recordVersion: string
}

export interface CommentDraft {
  body: string
  /** Preset section or evidence row the note refers to; empty for a general note */
  anchor: string
}

interface DraftSnapshot {
  userId: number | null
  reviews: Record<string, ReviewDraft>
  /** By "association:<id>" (new note), "reply:<comment id>" or "edit:<comment id>" */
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

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
const text = (value: unknown): string => (typeof value === 'string' ? value : '')

/** Stored JSON may come from another app version, so every field is checked before it is shown */
function parseReview(value: unknown): ReviewDraft | null {
  if (!isRecord(value)) return null
  const { score } = value
  const checks = emptyChecks()
  for (const { key } of REVIEW_CHECK_ITEMS) {
    checks[key] = isRecord(value.checks) && value.checks[key] === true
  }
  const draft: ReviewDraft = {
    checks,
    score:
      Number.isInteger(score) && Number(score) >= 0 && Number(score) <= 10 ? Number(score) : null,
    comment: text(value.comment),
    recordVersion: text(value.recordVersion)
  }
  return hasInput(draft) ? draft : null
}

function parseComment(value: unknown): CommentDraft | null {
  if (!isRecord(value)) return null
  const draft = { body: text(value.body), anchor: text(value.anchor) }
  return draft.body || draft.anchor ? draft : null
}

function parseAll<T>(value: unknown, parse: (_entry: unknown) => T | null): Record<string, T> {
  const drafts: Record<string, T> = {}
  for (const [key, entry] of Object.entries(isRecord(value) ? value : {})) {
    const draft = parse(entry)
    if (draft) drafts[key] = draft
  }
  return drafts
}

function removeStorage(): void {
  if (typeof window === 'undefined') return
  try {
    window.sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    // Storage unavailable: nothing was stored
  }
}

const signedOutAt = (): number => Number(window.localStorage.getItem(SIGNED_OUT_KEY)) || 0

/** What this tab stored, unless someone signed out since it was written (e.g. in another tab) */
function readStorage(): (DraftSnapshot & { userId: number }) | null {
  if (typeof window === 'undefined') return null
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY)
    if (raw === null) return null
    const stored: unknown = JSON.parse(raw)
    if (
      isRecord(stored) &&
      typeof stored.userId === 'number' &&
      typeof stored.savedAt === 'number' &&
      stored.savedAt > signedOutAt()
    ) {
      return {
        userId: stored.userId,
        reviews: parseAll(stored.reviews, parseReview),
        comments: parseAll(stored.comments, parseComment)
      }
    }
  } catch {
    // Unreadable counts as no drafts
  }
  removeStorage()
  return null
}

function writeStorage(snapshot: DraftSnapshot): void {
  // Without a user the stored drafts may belong to a session that is being restored
  if (typeof window === 'undefined' || snapshot.userId === null) return
  if (!Object.keys(snapshot.reviews).length && !Object.keys(snapshot.comments).length) {
    removeStorage()
    return
  }
  try {
    // Always after the last sign-out, even if the clock has been set back since
    const savedAt = Math.max(Date.now(), signedOutAt() + 1)
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ ...snapshot, savedAt }))
  } catch {
    // Private mode or quota: the drafts still live in memory
  }
}

// One store listens at a time: each Pinia (test) has its own, a hot reload keeps the store
let stopListening: (() => void) | null = null

export const useReviewDraftsStore = defineStore('reviewDrafts', () => {
  const auth = useAuthStore()
  const snapshot = ref<DraftSnapshot>(emptySnapshot())

  function load(userId: number | null): void {
    const stored = readStorage()
    if (stored && userId !== null && stored.userId !== userId) removeStorage()
    snapshot.value = stored?.userId === userId ? stored : emptySnapshot(userId)
  }

  /** Someone signed out: forget the drafts in memory and in the browser */
  function clear(): void {
    snapshot.value = emptySnapshot(auth.user?.id ?? null)
    removeStorage()
  }

  // Sync, so no input is written for the previous user
  watch(
    () => auth.user?.id ?? null,
    userId => load(userId),
    { immediate: true, flush: 'sync' }
  )

  if (typeof window !== 'undefined') {
    const onStorage = (event: { key: string | null; newValue: string | null }) => {
      if (event.key === SIGNED_OUT_KEY && event.newValue) clear()
    }
    const stop = () => {
      window.removeEventListener(SIGNED_OUT_EVENT, clear)
      window.removeEventListener('storage', onStorage)
    }
    stopListening?.()
    stopListening = stop
    window.addEventListener(SIGNED_OUT_EVENT, clear)
    window.addEventListener('storage', onStorage)
    onScopeDispose(stop)
  }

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

  return { reviewDraft, saveReviewDraft, commentDraft, saveCommentDraft }
})
