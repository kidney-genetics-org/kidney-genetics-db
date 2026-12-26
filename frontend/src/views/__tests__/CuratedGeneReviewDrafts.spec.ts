/** Review input must survive every refresh of the page around it (mounts the real CuratedGene) */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { h, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createHead } from '@unhead/vue/client'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/api/curation', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/curation')>()),
  curationApi: { listPublished: vi.fn() }
}))
vi.mock('@/api/genes', () => ({ geneApi: { getGene: vi.fn() } }))
vi.mock('@/api/reviews', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/reviews')>()),
  reviewsApi: {
    getGeneContext: vi.fn(),
    submitReview: vi.fn(),
    getOpenCount: vi.fn(),
    listComments: vi.fn()
  }
}))

import { toast } from 'vue-sonner'
import { curationApi, type Association, type AssociationList } from '@/api/curation'
import { geneApi } from '@/api/genes'
import {
  reviewsApi,
  type GeneReviewContext,
  type ReviewDecision,
  type SubmittedReviewResponse
} from '@/api/reviews'
import { TooltipProvider } from '@/components/ui/tooltip'
import { useAuthStore } from '@/stores/auth'
import type { User } from '@/types/auth'
import CuratedGene from '@/views/CuratedGene.vue'

const mockList = vi.mocked(curationApi.listPublished)
const mockContext = vi.mocked(reviewsApi.getGeneContext)
const mockSubmit = vi.mocked(reviewsApi.submitReview)

const association = (id: number, overrides: Partial<Association> = {}) =>
  ({
    id,
    gene_id: 1,
    gene_symbol: 'PKD1',
    disease_id: `MONDO:000000${id}`,
    disease_name: `Disease ${id}`,
    relationship_type: 'mendelian',
    evidence_strength: 'Definitive',
    citations: [],
    evidence_summary: `Synopsis ${id}`,
    status: 'published',
    approval_kind: 'ai',
    review_state: 'in_review',
    human_reviewed_at: null,
    curator_id: 1,
    created_at: '2026-10-01T00:00:00Z',
    updated_at: '2026-10-01T00:00:00Z',
    published_at: '2026-10-01T00:00:00Z',
    ...overrides
  }) as Association
const list = (...data: Association[]): AssociationList => ({
  data,
  meta: { total: data.length, limit: 100, offset: 0 }
})
const CONTEXT: GeneReviewContext = {
  assigned: true,
  assignment_id: 12,
  batch_number: 1,
  batch_position: 1,
  batch_total: 10,
  clinical_group: 'cyst_cilio',
  assignment_state: 'assigned',
  reviews_by_association: {},
  next_gene_symbol: null
}
const submitted = (id: number, decision: ReviewDecision): SubmittedReviewResponse => ({
  id: 100 + id,
  association_id: id,
  assignment_id: 12,
  score: 9,
  decision,
  comment: null,
  checks: {
    entity: false,
    lumping_splitting: false,
    evidence: false,
    classification: false,
    kidney_phenotype: false,
    summary: false
  },
  time_spent_seconds: 1,
  created_at: '2026-10-02T00:00:00Z',
  association_updated_at: '2026-10-02T00:00:00Z',
  review_state: null,
  human_reviewed_at: '2026-10-02T00:00:00Z',
  assignment_state: 'assigned'
})

/** A promise the test settles itself */
function deferred<T>() {
  let resolve!: (_value: T) => void
  let reject!: (_reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/** Each mount has its own Pinia, as after a page reload */
async function mountGene(userId = 9) {
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  auth.accessToken = 'token'
  auth.user = { id: userId, username: `u${userId}`, email: 'u@x', role: 'reviewer' } as User
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:rest(.*)', component: { render: () => null } }]
  })
  const symbol = ref('PKD1')
  const w = mount(
    { render: () => h(TooltipProvider, () => h(CuratedGene, { symbol: symbol.value })) },
    { global: { plugins: [router, pinia, createHead()] } }
  )
  await flushPromises()
  const button = (text: string) => w.findAll('aside button').find(b => b.text().includes(text))!
  return {
    w,
    auth,
    symbol,
    button,
    comment: () => (w.get('#review-comment').element as { value: string }).value,
    score: (n: number) => w.findAll('[role="radio"]')[n]!
  }
}

describe('CuratedGene review drafts', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.sessionStorage.clear()
    window.localStorage.clear()
    mockList.mockResolvedValue(list(association(1), association(2)))
    vi.mocked(geneApi.getGene).mockResolvedValue({ evidence_score: 87.3 } as never)
    mockContext.mockResolvedValue(CONTEXT)
    vi.mocked(reviewsApi.getOpenCount).mockResolvedValue(1)
    vi.mocked(reviewsApi.listComments).mockResolvedValue([])
  })

  it('keeps the draft of one association when another one is submitted', async () => {
    const { w, button, comment, score } = await mountGene()
    await button('Disease 2').trigger('click')
    await w.findAll('aside input[type="checkbox"]')[1]!.setValue(true)
    await score(4).trigger('click')
    await w.get('#review-comment').setValue('Draft for 2')

    await button('Disease 1').trigger('click')
    expect(comment()).toBe('')
    await score(9).trigger('click')
    mockSubmit.mockResolvedValue(submitted(1, 'release'))
    const refresh = deferred<AssociationList>()
    mockList.mockReturnValue(refresh.promise)
    mockContext.mockReturnValue(new Promise(() => {}))
    await button('Release').trigger('click')
    await flushPromises()

    // Before the refresh answers: the decision shows, and the page is not a skeleton again
    expect(w.find('[data-state="loading"]').exists()).toBe(false)
    expect(w.get('[data-testid="existing-review-summary"]').text()).toContain('Released')

    refresh.resolve(
      list(
        association(1, { review_state: null, human_reviewed_at: '2026-10-02T00:00:00Z' }),
        association(2)
      )
    )
    await flushPromises()
    await button('Disease 2').trigger('click')
    expect(comment()).toBe('Draft for 2')
    expect(score(4).attributes('aria-checked')).toBe('true')
    const box = w.findAll('aside input[type="checkbox"]')[1]!.element as { checked: boolean }
    expect(box.checked).toBe(true)
  })

  it('decides nothing on a changed record until the reviewer has seen the change', async () => {
    const { w, button, comment, score } = await mountGene()
    const ticked = () => w.findAll('aside input:checked').length
    await button('Check all 6').trigger('click')
    expect(ticked()).toBe(6)
    await score(8).trigger('click')
    await w.get('#review-comment').setValue('Points look right')
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })
    await button('Release').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="record-changed-notice"]').exists()).toBe(false)

    mockList.mockResolvedValue(
      list(
        association(1, { updated_at: '2026-10-05T00:00:00Z', evidence_summary: 'New synopsis' }),
        association(2)
      )
    )
    await button('Reload record').trigger('click')
    await flushPromises()

    expect(w.text()).toContain('New synopsis')
    expect(w.find('aside [role="alert"]').exists()).toBe(false)
    expect(comment()).toBe('Points look right')
    expect(score(8).attributes('aria-checked')).toBe('true')
    // The notice is where the decision is made; the ticks were for the old content
    const notice = w.get(
      '[data-testid="review-decision-footer"] [data-testid="record-changed-notice"]'
    )
    expect(notice.text()).toContain('This record changed')
    expect(ticked()).toBe(0)
    for (const text of ['Release', 'minor edits', 'Do not release', 'Outside my expertise']) {
      expect(button(text).attributes('disabled'), text).toBeDefined()
      button(text).element.dispatchEvent(new Event('click'))
    }
    await flushPromises()
    expect(mockSubmit).toHaveBeenCalledTimes(1)

    // The reviewer confirms, and the next submit is for the version and checks now shown
    await button('I have seen the change').trigger('click')
    expect(w.find('[data-testid="record-changed-notice"]').exists()).toBe(false)
    expect(comment()).toBe('Points look right')
    expect(ticked()).toBe(0)
    await w.findAll('aside input[type="checkbox"]')[0]!.setValue(true)
    mockSubmit.mockResolvedValueOnce(submitted(1, 'release'))
    await button('Release').trigger('click')
    expect(mockSubmit).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({
        expected_updated_at: '2026-10-05T00:00:00Z',
        checks: expect.objectContaining({ entity: true, evidence: false })
      })
    )
  })

  it('moves focus to the change notice after "Reload record", and fetches the comments again', async () => {
    const { w, button, score } = await mountGene()
    document.body.append(w.element)
    await score(8).trigger('click')
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })
    await button('Release').trigger('click')
    await flushPromises()
    expect(reviewsApi.listComments).toHaveBeenCalledTimes(1)
    mockList.mockResolvedValue(list(association(1, { updated_at: '2026-10-05T00:00:00Z' })))
    await button('Reload record').trigger('click')
    await flushPromises()
    expect(document.activeElement?.getAttribute('data-testid')).toBe('record-changed-notice')
    expect(reviewsApi.listComments).toHaveBeenCalledTimes(2)
    await button('I have seen the change').trigger('click')
    expect(document.activeElement?.textContent).toContain('Check all 6')
    w.unmount()
  })

  it('still offers "Reload record" when the conflict arrived while another record was open', async () => {
    mockList.mockResolvedValue(
      list(association(1), association(2, { updated_at: '2026-10-03T00:00:00Z' }))
    )
    const { w, button, score } = await mountGene()
    await score(9).trigger('click')
    const answer = deferred<SubmittedReviewResponse>()
    mockSubmit.mockReturnValueOnce(answer.promise)
    await button('Release').trigger('click')
    await button('Disease 2').trigger('click')
    answer.reject({ response: { status: 409 } })
    await flushPromises()
    expect(button('Reload record')).toBeUndefined()
    await button('Disease 1').trigger('click')
    expect(w.get('aside [role="alert"]').text()).toContain('This record changed')
    // Looking at the other one again does not lose it either
    await button('Disease 2').trigger('click')
    await button('Disease 1').trigger('click')
    expect(button('Reload record')).toBeDefined()
  })

  it('freezes the form while the decision is being sent', async () => {
    const { w, button, comment, score } = await mountGene()
    await score(9).trigger('click')
    await w.get('#review-comment').setValue('As sent')
    const answer = deferred<SubmittedReviewResponse>()
    mockSubmit.mockReturnValueOnce(answer.promise)
    await button('Release').trigger('click')
    const inputs = w.findAll('aside input, #review-comment, aside [role="radio"]')
    expect(inputs).toHaveLength(6 + 1 + 11)
    expect(inputs.filter(i => i.attributes('disabled') === undefined)).toHaveLength(0)

    // Another association can be reviewed meanwhile, just not submitted yet
    await button('Disease 2').trigger('click')
    await w.get('#review-comment').setValue('On 2')
    expect(comment()).toBe('On 2')
    await button('Disease 1').trigger('click')
    answer.reject({ response: { status: 503 } })
    await flushPromises()
    expect(w.get('#review-comment').attributes('disabled')).toBeUndefined()
    expect(comment()).toBe('As sent')
  })

  it('shows the unsent comment when a reload finds the assignment closed', async () => {
    const { w, button, score } = await mountGene()
    document.body.append(w.element)
    await score(8).trigger('click')
    await w.get('#review-comment').setValue('Worth keeping')
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })
    await button('Release').trigger('click')
    await flushPromises()

    const closed = { review_state: null, updated_at: '2026-10-05T00:00:00Z' }
    mockList.mockResolvedValue(list(association(1, closed), association(2)))
    // The assignment is known after the record, whose change notice has focus by then
    const context = deferred<GeneReviewContext>()
    mockContext.mockReturnValue(context.promise)
    await button('Reload record').trigger('click')
    await flushPromises()
    expect(document.activeElement?.getAttribute('data-testid')).toBe('record-changed-notice')
    context.resolve({ ...CONTEXT, assignment_state: 'completed' })
    await flushPromises()
    expect(document.activeElement?.getAttribute('data-testid')).toBe('closed-assignment')
    expect(w.get('aside').text()).toContain('This assignment is complete.')
    expect(w.get('[data-testid="unsent-comment"]').text()).toContain('Worth keeping')
    w.unmount()
  })

  it('shows the unsent comment when a reload finds the gene taken back', async () => {
    const { w, button, score } = await mountGene()
    document.body.append(w.element)
    await score(8).trigger('click')
    await w.get('#review-comment').setValue('Worth keeping')
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })
    await button('Release').trigger('click')
    await flushPromises()

    // The API leaves out a withdrawn assignment
    mockContext.mockResolvedValue({
      ...CONTEXT,
      assigned: false,
      assignment_id: null,
      assignment_state: null
    })
    await button('Reload record').trigger('click')
    await flushPromises()
    expect(w.get('aside').text()).toContain('This gene is no longer assigned to you.')
    expect(w.get('[data-testid="unsent-comment"]').text()).toContain('Worth keeping')
    w.unmount()
  })

  it.each([
    ['another association is left', [association(2)]],
    ['none is left', []]
  ])('shows the unsent text when a reload finds the record withdrawn and %s', async (_, left) => {
    const { w, button, score } = await mountGene()
    document.body.append(w.element)
    await score(8).trigger('click')
    await w.get('#review-comment').setValue('Half an hour of work')
    await w.get('[aria-label="New internal review comment"]').setValue('A note too')
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })
    await button('Release').trigger('click')
    await flushPromises()
    mockList.mockResolvedValue(list(...left))
    await button('Reload record').trigger('click')
    await flushPromises()

    const notice = w.get('[data-testid="withdrawn-notice"]')
    expect(notice.text()).toContain('Disease 1 (MONDO:0000001) was withdrawn')
    expect(notice.text()).toContain('Half an hour of work')
    expect(notice.text()).toContain('A note too')
    expect(document.activeElement).toBe(notice.element)
    if (left.length) {
      expect((w.get('#review-comment').element as { value: string }).value).toBe('')
    }

    await notice.get('button').trigger('click')
    expect(w.find('[data-testid="withdrawn-notice"]').exists()).toBe(false)
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain('Half an hour')
    w.unmount()
  })

  it('keeps the page and the input when a refresh fails', async () => {
    const { w, button, comment, score } = await mountGene()
    await score(8).trigger('click')
    await w.get('#review-comment').setValue('Still here')
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })
    await button('Release').trigger('click')
    await flushPromises()

    mockList.mockRejectedValue(new Error('offline'))
    mockContext.mockRejectedValue(new Error('offline'))
    await button('Reload record').trigger('click')
    await flushPromises()
    expect(comment()).toBe('Still here')
    expect(w.find('[data-state="error"]').exists()).toBe(false)
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('Could not refresh'))
  })

  it('restores drafts after a reload for the same user only, and never uses localStorage', async () => {
    const first = await mountGene()
    await first.w.get('#review-comment').setValue('Confidential note')
    first.w.unmount()
    expect(JSON.stringify({ ...window.localStorage })).not.toContain('Confidential')

    const reloaded = await mountGene()
    expect(reloaded.comment()).toBe('Confidential note')
    reloaded.w.unmount()

    const colleague = await mountGene(10)
    expect(colleague.comment()).toBe('')
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain('Confidential')
  })

  it('removes drafts from the browser on submit and on sign-out', async () => {
    const { w, auth, button, score } = await mountGene()
    await w.get('#review-comment').setValue('Sent note')
    await score(9).trigger('click')
    expect(JSON.stringify({ ...window.sessionStorage })).toContain('Sent note')
    mockSubmit.mockResolvedValue(submitted(1, 'release'))
    await button('Release').trigger('click')
    await flushPromises()
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain('Sent note')

    await button('Disease 2').trigger('click')
    await w.get('#review-comment').setValue('Unsent note')
    expect(JSON.stringify({ ...window.sessionStorage })).toContain('Unsent note')
    auth.user = null
    window.dispatchEvent(new CustomEvent('auth:signed-out'))
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain('Unsent note')
  })

  it('tells the reviewer when a submit fails after they opened another association', async () => {
    const { w, button, comment, score } = await mountGene()
    await score(9).trigger('click')
    await w.get('#review-comment').setValue('Note on 1')
    const answer = deferred<SubmittedReviewResponse>()
    mockSubmit.mockReturnValueOnce(answer.promise)
    await button('Release').trigger('click')
    await button('Disease 2').trigger('click')
    answer.reject({ response: { status: 503, data: { error: { detail: 'Try later' } } } })
    await flushPromises()

    expect(w.find('aside [role="alert"]').exists()).toBe(false) // not an error of Disease 2
    expect(toast.error).toHaveBeenCalledWith(
      expect.stringContaining('Disease 1'),
      expect.objectContaining({ description: expect.stringContaining('Try later') })
    )
    await button('Disease 1').trigger('click')
    expect(comment()).toBe('Note on 1')
    expect(w.get('aside [role="alert"]').text()).toContain('Try later')
  })

  it('never shows the previous gene under a new symbol, even when its answer is late', async () => {
    const { w, symbol } = await mountGene()
    expect(w.text()).toContain('Synopsis 1')
    expect(w.get('[data-testid="kgdb-score"]').text()).toContain('87.3')

    const slow = deferred<AssociationList>()
    const slowContext = deferred<GeneReviewContext>()
    mockList.mockReturnValueOnce(slow.promise)
    mockContext.mockReturnValueOnce(slowContext.promise)
    symbol.value = 'PKD2'
    await flushPromises()
    expect(w.find('[data-state="loading"]').exists()).toBe(true)
    expect(w.text()).not.toContain('Synopsis 1')
    expect(w.get('[data-testid="kgdb-score"]').text()).not.toContain('87.3')

    mockList.mockResolvedValueOnce(
      list(association(7, { gene_symbol: 'UMOD', evidence_summary: 'UMOD synopsis' }))
    )
    mockContext.mockResolvedValueOnce({ ...CONTEXT, assigned: false, assignment_id: null })
    symbol.value = 'UMOD'
    await flushPromises()
    slow.resolve(list(association(5, { evidence_summary: 'PKD2 synopsis' })))
    slowContext.resolve(CONTEXT)
    await flushPromises()
    expect(w.text()).toContain('UMOD synopsis')
    expect(w.text()).not.toContain('PKD2 synopsis')
    expect(w.find('aside[aria-label="Your review"]').exists()).toBe(false)
  })
})
