import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

import { useAuthStore } from '@/stores/auth'
import { emptyChecks, useReviewDraftsStore, type ReviewDraft } from '@/stores/reviewDrafts'
import type { User } from '@/types/auth'

const KEY = 'kgdb-review-drafts'
const stored = () => window.sessionStorage.getItem(KEY)
const user = (id: number) => ({ id, username: `u${id}`, email: 'u@x', role: 'reviewer' }) as User
const draft = (comment: string): ReviewDraft => ({
  checks: emptyChecks(),
  score: 8,
  comment,
  recordVersion: 'v1'
})

/** Each call is a page load with its own Pinia */
function openPage(userId: number | null) {
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  auth.user = userId === null ? null : user(userId)
  return { auth, drafts: useReviewDraftsStore(pinia) }
}
function openPageWithDraft() {
  const page = openPage(9)
  page.drafts.saveReviewDraft(1, draft('Half an hour of work'))
  expect(stored()).toContain('Half an hour')
  return page
}

describe('reviewDrafts store', () => {
  beforeEach(() => {
    window.sessionStorage.clear()
    window.localStorage.clear()
  })

  it('brings the drafts back when the session is restored after an outage', async () => {
    const { auth, drafts } = openPageWithDraft()
    auth.user = null // expired, or the API is down
    expect(drafts.reviewDraft(1)).toBeNull()
    drafts.saveReviewDraft(2, draft('typed without a session'))
    expect(stored()).toContain('Half an hour')
    expect(stored()).not.toContain('without a session')
    auth.user = user(9)
    expect(drafts.reviewDraft(1)?.comment).toBe('Half an hour of work')
    expect(drafts.reviewDraft(2)).toBeNull()
  })

  it('keeps the stored drafts on a reload that ends without a session', async () => {
    openPageWithDraft()
    const { auth, drafts } = openPage(null)
    await auth.initialize()
    await auth.initReady
    await Promise.resolve()
    expect(drafts.reviewDraft(1)).toBeNull()
    expect(stored()).toContain('Half an hour')
    auth.user = user(9)
    expect(drafts.reviewDraft(1)?.comment).toBe('Half an hour of work')
  })

  it('removes the drafts when the user signs out in this tab or another one', () => {
    const here = openPageWithDraft()
    window.dispatchEvent(new CustomEvent('auth:signed-out'))
    expect(here.drafts.reviewDraft(1)).toBeNull()
    expect(stored()).toBeNull()

    const other = openPageWithDraft()
    window.dispatchEvent(new window.StorageEvent('storage', { key: 'user', newValue: null }))
    expect(stored()).not.toBeNull()
    window.dispatchEvent(
      new window.StorageEvent('storage', { key: 'kgdb-signed-out', newValue: '1' })
    )
    expect(other.drafts.reviewDraft(1)).toBeNull()
    expect(stored()).toBeNull()
  })

  it('also when the session was already gone at sign-out', () => {
    const { auth } = openPageWithDraft()
    auth.user = null
    window.dispatchEvent(new CustomEvent('auth:signed-out'))
    expect(stored()).toBeNull()
  })

  it('drops drafts written before a sign-out it did not see, and keeps later ones', () => {
    openPageWithDraft()
    window.localStorage.setItem('kgdb-signed-out', String(Date.now() + 1000))
    expect(openPage(9).drafts.reviewDraft(1)).toBeNull()
    expect(stored()).toBeNull()

    window.localStorage.setItem('kgdb-signed-out', String(Date.now() - 1000))
    openPageWithDraft()
    expect(openPage(9).drafts.reviewDraft(1)).not.toBeNull()
  })

  it('keeps drafts written after a sign-out whose clock was ahead', () => {
    window.localStorage.setItem('kgdb-signed-out', String(Date.now() + 3_600_000))
    openPageWithDraft()
    expect(openPage(9).drafts.reviewDraft(1)?.comment).toBe('Half an hour of work')
  })

  it('removes the drafts of another user who signs in', () => {
    const { auth, drafts } = openPageWithDraft()
    auth.user = null
    auth.user = user(10)
    expect(drafts.reviewDraft(1)).toBeNull()
    expect(stored()).toBeNull()
  })

  it.each([
    'not json',
    'null',
    '[]',
    '5',
    '{"userId":9}',
    '{"userId":"9","savedAt":9e15,"reviews":{"1":{"comment":"x"}}}',
    '{"userId":9,"savedAt":9e15,"reviews":"s","comments":[1]}',
    '{"userId":9,"savedAt":9e15,"reviews":{"1":null,"2":{}},"comments":{"association:1":"s"}}'
  ])('ignores unusable stored data: %s', raw => {
    window.sessionStorage.setItem(KEY, raw)
    const { drafts } = openPage(9)
    expect(drafts.reviewDraft(1)).toBeNull()
    expect(drafts.commentDraft('association:1')).toEqual({ body: '', anchor: '' })
    drafts.saveReviewDraft(1, draft('New'))
    expect(stored()).toContain('New')
  })

  it('repairs entries with missing or wrong fields', () => {
    const reviews = {
      1: { comment: 'Kept', score: '9' },
      2: { checks: { entity: true, evidence: 'yes', old: true }, score: 11 }
    }
    const comments = { 'association:1': { body: 'Note', anchor: 4 } }
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ userId: 9, savedAt: Date.now(), reviews, comments })
    )
    const { drafts } = openPage(9)
    expect(drafts.reviewDraft(1)).toEqual({
      checks: emptyChecks(),
      score: null,
      comment: 'Kept',
      recordVersion: ''
    })
    expect(drafts.reviewDraft(2)).toMatchObject({
      checks: { ...emptyChecks(), entity: true },
      score: null
    })
    expect(drafts.commentDraft('association:1')).toEqual({ body: 'Note', anchor: '' })
  })
})
