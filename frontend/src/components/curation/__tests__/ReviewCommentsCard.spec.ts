import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { QUICK_COMMENT_TEMPLATES, reviewsApi, type ReviewCommentItem } from '@/api/reviews'
import { toast } from 'vue-sonner'
import ReviewCommentsCard from '@/components/curation/ReviewCommentsCard.vue'

vi.mock('vue-sonner', () => ({ toast: { error: vi.fn() } }))
vi.mock('@/api/reviews', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/reviews')>()),
  reviewsApi: {
    listComments: vi.fn(),
    createComment: vi.fn(),
    updateComment: vi.fn()
  }
}))

const mockListComments = vi.mocked(reviewsApi.listComments)
const mockCreateComment = vi.mocked(reviewsApi.createComment)
const mockUpdateComment = vi.mocked(reviewsApi.updateComment)

const NOW = new Date().toISOString()

function makeComment(overrides: Partial<ReviewCommentItem> = {}): ReviewCommentItem {
  return {
    id: 1,
    association_id: 42,
    parent_id: null,
    anchor_path: 'genetic.probands[0]',
    author_id: 10,
    author_name: 'Dr. Alice Nephro',
    author_role: 'reviewer',
    body: 'Check zygosity for proband P1 in PMID:31000001.',
    status: 'open',
    external_comment_id: 'gc-cmt-101',
    can_edit: true,
    created_at: NOW,
    updated_at: NOW,
    ...overrides
  }
}

describe('ReviewCommentsCard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
  })

  it('loads and renders threaded comments with metadata, badges, and All/Open filtering', async () => {
    const rootOpen = makeComment({
      id: 1,
      anchor_path: 'genetic.probands[0]',
      status: 'open',
      external_comment_id: 'gc-cmt-101'
    })
    const reply = makeComment({
      id: 2,
      parent_id: 1,
      anchor_path: null,
      author_id: 11,
      author_name: 'Bob Curator',
      author_role: 'curator',
      body: 'Confirmed biallelic inheritance in Table 2.',
      status: 'open',
      external_comment_id: null,
      can_edit: false
    })
    const rootResolved = makeComment({
      id: 3,
      anchor_path: 'synopsis',
      author_id: 12,
      author_name: 'Dr. Clara Reviewer',
      author_role: 'reviewer',
      body: 'Synopsis wording looks good now.',
      status: 'resolved',
      external_comment_id: null,
      can_edit: false
    })

    mockListComments.mockResolvedValue([rootOpen, reply, rootResolved])

    const w = mount(ReviewCommentsCard, {
      props: {
        associationId: 42,
        associationLabel: 'Polycystic kidney disease 3 (MONDO:0010916)'
      }
    })
    await flushPromises()

    expect(mockListComments).toHaveBeenCalledWith(42)
    expect(w.text()).toContain('Internal review discussion')
    expect(w.text()).toContain('Internal only')
    expect(w.text()).toContain('1 open · 1 resolved')
    expect(w.text()).toContain('Polycystic kidney disease 3 (MONDO:0010916)')

    const thread1 = w.get('[data-testid="comment-thread-1"]')
    expect(thread1.text()).toContain('Dr. Alice Nephro')
    expect(thread1.text()).toContain('Reviewer')
    expect(thread1.text()).toContain('Probands · row 1')
    expect(thread1.get('[title="genetic.probands[0]"]').classes()).not.toContain('font-mono')
    expect(thread1.text()).toContain('Synced to Gene Curator')
    expect(thread1.text()).toContain('Check zygosity for proband P1 in PMID:31000001.')

    const replyEl = thread1.get('[data-testid="comment-reply-2"]')
    expect(replyEl.text()).toContain('Bob Curator')
    expect(replyEl.text()).toContain('Curator')
    expect(replyEl.text()).toContain('Confirmed biallelic inheritance in Table 2.')

    const thread3 = w.get('[data-testid="comment-thread-3"]')
    expect(thread3.text()).toContain('Synopsis')
    expect(thread3.text()).toContain('Resolved')

    // Filter to Open only hides fully resolved thread 3
    const openFilterBtn = w.findAll('button[aria-pressed]').find(b => b.text() === 'Open')!
    await openFilterBtn.trigger('click')
    expect(openFilterBtn.attributes('aria-pressed')).toBe('true')
    expect(w.find('[data-testid="comment-thread-1"]').exists()).toBe(true)
    expect(w.find('[data-testid="comment-thread-3"]').exists()).toBe(false)
  })

  it('posts a row-anchored comment and emits clear-anchor after submission', async () => {
    mockListComments.mockResolvedValue([])
    const created = makeComment({
      id: 20,
      anchor_path: 'experimental.models[1]',
      body: 'Mouse knockout recapitulates renal cysts.'
    })
    mockCreateComment.mockResolvedValue(created)

    const w = mount(ReviewCommentsCard, {
      props: {
        associationId: 42,
        selectedAnchor: 'experimental.models[1]'
      }
    })
    await flushPromises()

    const pill = w.get('[data-testid="selected-anchor-pill"]')
    expect(pill.text()).toContain('Anchored to:')
    expect(pill.text()).toContain('Models · row 2')
    const anchorLabel = pill.get('[title="experimental.models[1]"]')
    expect(anchorLabel.text()).toBe('Models · row 2')
    expect(anchorLabel.classes()).not.toContain('font-mono')

    const textarea = w.get('textarea[aria-label="New internal review comment"]')
    await textarea.setValue('Mouse knockout recapitulates renal cysts.')
    await w.get('form').trigger('submit')
    await flushPromises()

    expect(mockCreateComment).toHaveBeenCalledWith(42, {
      body: 'Mouse knockout recapitulates renal cysts.',
      anchor_path: 'experimental.models[1]'
    })
    expect(w.emitted('clear-anchor')).toHaveLength(1)
    expect(w.get('[data-testid="comment-thread-20"]').text()).toContain(
      'Mouse knockout recapitulates renal cysts.'
    )
  })

  it('replies to an existing thread', async () => {
    const root = makeComment({ id: 5, body: 'Should we count family F2?' })
    const createdReply = makeComment({
      id: 6,
      parent_id: 5,
      anchor_path: null,
      author_name: 'Curator Lead',
      author_role: 'curator',
      body: 'Yes, independent segregation reported.'
    })
    mockListComments.mockResolvedValue([root])
    mockCreateComment.mockResolvedValue(createdReply)

    const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
    await flushPromises()

    const thread = w.get('[data-testid="comment-thread-5"]')
    const replyBtn = thread.findAll('button').find(b => b.text().trim() === 'Reply')!
    await replyBtn.trigger('click')

    const replyInput = thread.get('textarea[aria-label="Reply to comment"]')
    await replyInput.setValue('Yes, independent segregation reported.')
    const postReplyBtn = thread.findAll('button').find(b => b.text().trim() === 'Post reply')!
    await postReplyBtn.trigger('click')
    await flushPromises()

    expect(mockCreateComment).toHaveBeenCalledWith(42, {
      body: 'Yes, independent segregation reported.',
      parent_id: 5
    })
    expect(thread.get('[data-testid="comment-reply-6"]').text()).toContain(
      'Yes, independent segregation reported.'
    )
  })

  it('resolves and reopens a comment', async () => {
    const root = makeComment({ id: 7, status: 'open' })
    mockListComments.mockResolvedValue([root])
    mockUpdateComment
      .mockResolvedValueOnce({ ...root, status: 'resolved' })
      .mockResolvedValueOnce({ ...root, status: 'open' })

    const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
    await flushPromises()

    const thread = w.get('[data-testid="comment-thread-7"]')
    const resolveBtn = thread.findAll('button').find(b => b.text().trim() === 'Resolve')!
    await resolveBtn.trigger('click')
    await flushPromises()

    expect(mockUpdateComment).toHaveBeenNthCalledWith(1, 7, { status: 'resolved' })
    expect(w.text()).toContain('0 open · 1 resolved')

    const reopenBtn = thread.findAll('button').find(b => b.text().trim() === 'Reopen')!
    await reopenBtn.trigger('click')
    await flushPromises()

    expect(mockUpdateComment).toHaveBeenNthCalledWith(2, 7, { status: 'open' })
    expect(w.text()).toContain('1 open · 0 resolved')
  })

  it('edits own comment only when can_edit is true and saves updated body', async () => {
    const editable = makeComment({ id: 8, body: 'Original note', can_edit: true })
    const readOnly = makeComment({ id: 9, body: 'Other reviewer note', can_edit: false })
    mockListComments.mockResolvedValue([editable, readOnly])
    mockUpdateComment.mockResolvedValue({ ...editable, body: 'Updated note text' })

    const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
    await flushPromises()

    const readOnlyThread = w.get('[data-testid="comment-thread-9"]')
    expect(readOnlyThread.findAll('button').find(b => b.text().trim() === 'Edit')).toBeUndefined()

    const editableThread = w.get('[data-testid="comment-thread-8"]')
    const editBtn = editableThread.findAll('button').find(b => b.text().trim() === 'Edit')!
    await editBtn.trigger('click')

    const editTextarea = editableThread.get('textarea[aria-label="Edit comment"]')
    expect((editTextarea.element as { value: string }).value).toBe('Original note')
    await editTextarea.setValue('Updated note text')

    const saveBtn = editableThread.findAll('button').find(b => b.text().trim() === 'Save')!
    await saveBtn.trigger('click')
    await flushPromises()

    expect(mockUpdateComment).toHaveBeenCalledWith(8, { body: 'Updated note text' })
    expect(editableThread.text()).toContain('Updated note text')
  })

  it('shows inline API error alert when posting fails', async () => {
    mockListComments.mockResolvedValue([])
    mockCreateComment.mockRejectedValue({
      response: { data: { error: { message: 'Association is locked for review.' } } }
    })

    const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
    await flushPromises()

    await w.get('textarea[aria-label="New internal review comment"]').setValue('Test note')
    await w.get('form').trigger('submit')
    await flushPromises()

    expect(w.get('[role="alert"]').text()).toContain('Association is locked for review.')
  })

  it('inserts quick comment templates into the new-comment textarea and focuses it', async () => {
    mockListComments.mockResolvedValue([])

    const w = mount(ReviewCommentsCard, {
      props: { associationId: 42 },
      attachTo: document.body
    })
    await flushPromises()

    const textarea = w.get('textarea[aria-label="New internal review comment"]')
    const firstTpl = QUICK_COMMENT_TEMPLATES[0]!
    const secondTpl = QUICK_COMMENT_TEMPLATES[2]!

    const firstBtn = w.findAll('button').find(b => b.text().trim() === firstTpl)!
    await firstBtn.trigger('click')
    expect((textarea.element as { value: string }).value).toBe(firstTpl)
    expect(document.activeElement).toBe(textarea.element)

    const secondBtn = w.findAll('button').find(b => b.text().trim() === secondTpl)!
    await secondBtn.trigger('click')
    expect((textarea.element as { value: string }).value).toBe(`${firstTpl}\n${secondTpl}`)
    w.unmount()
  })

  it('humanizes known section and row anchors while keeping unknown paths monospace', async () => {
    mockListComments.mockResolvedValue([
      makeComment({ id: 30, anchor_path: 'lumping_splitting', body: 'Check split rationale.' }),
      makeComment({ id: 31, anchor_path: 'genetic.probands[0]', body: 'First proband note.' }),
      makeComment({ id: 32, anchor_path: 'genetic.segregation[2]', body: 'Third family note.' }),
      makeComment({ id: 33, anchor_path: 'association.studies[0]', body: 'Study note.' }),
      makeComment({ id: 34, anchor_path: 'contradictory_evidence[0]', body: 'Refuting paper.' }),
      makeComment({ id: 35, anchor_path: 'custom.unknown_row[0]', body: 'Custom anchor.' })
    ])

    const w = mount(ReviewCommentsCard, {
      props: {
        associationId: 42,
        selectedAnchor: 'lumping_splitting'
      }
    })
    await flushPromises()

    // Composer pill humanizes lumping_splitting and keeps raw path in title
    const pill = w.get('[data-testid="selected-anchor-pill"]')
    const pillLabel = pill.get('[title="lumping_splitting"]')
    expect(pillLabel.text()).toBe('Lumping & splitting')
    expect(pillLabel.classes()).not.toContain('font-mono')

    // Composer pill humanizes row anchor
    await w.setProps({ selectedAnchor: 'genetic.probands[0]' })
    const rowPillLabel = w.get('[data-testid="selected-anchor-pill"] [title="genetic.probands[0]"]')
    expect(rowPillLabel.text()).toBe('Probands · row 1')
    expect(rowPillLabel.classes()).not.toContain('font-mono')

    // Thread badges
    expect(w.get('[data-testid="comment-thread-30"]').text()).toContain('Lumping & splitting')
    expect(w.get('[data-testid="comment-thread-31"]').text()).toContain('Probands · row 1')
    expect(w.get('[data-testid="comment-thread-32"]').text()).toContain('Segregation · row 3')
    expect(w.get('[data-testid="comment-thread-33"]').text()).toContain(
      'Association studies · row 1'
    )
    expect(w.get('[data-testid="comment-thread-34"]').text()).toContain(
      'Contradictory evidence · row 1'
    )

    const unknownBadge = w.get('[data-testid="comment-thread-35"] [title="custom.unknown_row[0]"]')
    expect(unknownBadge.text()).toBe('custom.unknown_row[0]')
    expect(unknownBadge.classes()).toContain('font-mono')
  })

  describe('switching association', () => {
    const composer = 'textarea[aria-label="New internal review comment"]'
    const valueOf = (w: ReturnType<typeof mount>, selector: string) =>
      (w.get(selector).element as { value: string }).value

    it('keeps one draft per association and thread and never carries it over', async () => {
      mockListComments.mockImplementation(async id =>
        id === 42 ? [makeComment({ id: 5, body: 'Root on 42' })] : []
      )
      const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
      await flushPromises()
      await w.get('#review-comment-anchor').setValue('synopsis')
      await w.get(composer).setValue('Only for 42')
      const reply = () => w.findAll('button').find(b => b.text().trim() === 'Reply')!
      await reply().trigger('click')
      await w.get('textarea[aria-label="Reply to comment"]').setValue('Reply on 42')

      await w.setProps({ associationId: 43 })
      await flushPromises()
      expect(valueOf(w, composer)).toBe('')
      expect(valueOf(w, '#review-comment-anchor')).toBe('')

      await w.setProps({ associationId: 42 })
      await flushPromises()
      expect(valueOf(w, composer)).toBe('Only for 42')
      expect(valueOf(w, '#review-comment-anchor')).toBe('synopsis')
      await reply().trigger('click')
      expect(valueOf(w, 'textarea[aria-label="Reply to comment"]')).toBe('Reply on 42')
    })

    it('does not show a comment posted on the previous association', async () => {
      mockListComments.mockResolvedValue([])
      let post!: (_created: ReviewCommentItem) => void
      mockCreateComment.mockReturnValue(new Promise(resolve => (post = resolve)))
      const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
      await flushPromises()
      await w.get(composer).setValue('Note for 42')
      await w.get('form').trigger('submit')
      await w.setProps({ associationId: 43 })
      await w.get(composer).setValue('Draft for 43')
      post(makeComment({ id: 50, body: 'Note for 42' }))
      await flushPromises()

      expect(mockCreateComment).toHaveBeenCalledWith(42, { body: 'Note for 42', anchor_path: null })
      expect(w.find('[data-testid="comment-thread-50"]').exists()).toBe(false)
      expect(valueOf(w, composer)).toBe('Draft for 43')
      await w.setProps({ associationId: 42 })
      expect(valueOf(w, composer)).toBe('') // sent
    })

    it('keeps the text of a failed post, also after moving on', async () => {
      mockListComments.mockResolvedValue([])
      let refuse!: (_reason: unknown) => void
      mockCreateComment.mockReturnValue(new Promise((_, reject) => (refuse = reject)))
      const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
      await flushPromises()
      await w.get(composer).setValue('Do not lose me')
      await w.get('form').trigger('submit')
      await w.setProps({ associationId: 43 })
      await flushPromises()
      refuse({ response: { data: { error: { detail: 'Service unavailable' } } } })
      await flushPromises()

      expect(w.find('[role="alert"]').exists()).toBe(false) // not an error of 43
      expect(toast.error).toHaveBeenCalledWith(
        expect.any(String),
        expect.objectContaining({ description: expect.stringContaining('Service unavailable') })
      )
      await w.setProps({ associationId: 42 })
      expect(valueOf(w, composer)).toBe('Do not lose me')
    })

    it('keeps the evidence row of a note, and posts it there', async () => {
      mockListComments.mockResolvedValue([])
      mockCreateComment.mockResolvedValue(makeComment({ id: 51 }))
      const row = 'genetic.probands[2]'
      const w = mount(ReviewCommentsCard, { props: { associationId: 42, selectedAnchor: row } })
      await flushPromises()
      await w.get(composer).setValue('Counted twice')
      await w.setProps({ associationId: 43, selectedAnchor: null })
      expect(w.find('[data-testid="selected-anchor-pill"]').exists()).toBe(false)
      await w.setProps({ associationId: 42 })
      expect(w.get('[data-testid="selected-anchor-pill"]').text()).toContain('Probands · row 3')
      await w.get('form').trigger('submit')
      await flushPromises()
      expect(mockCreateComment).toHaveBeenCalledWith(42, {
        body: 'Counted twice',
        anchor_path: row
      })
      expect(w.find('[data-testid="selected-anchor-pill"]').exists()).toBe(false)
    })

    it('clears a kept evidence row, and follows a row clicked later', async () => {
      mockListComments.mockResolvedValue([])
      const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
      await w.get(composer).setValue('Which row?')
      await w.setProps({ selectedAnchor: 'genetic.cohort[0]' })
      await w.setProps({ selectedAnchor: null })
      const pill = () => w.find('[data-testid="selected-anchor-pill"]')
      expect(pill().text()).toContain('Cohort · row 1')
      await w.get('[aria-label="Clear anchor"]').trigger('click')
      expect(pill().exists()).toBe(false)
      expect(valueOf(w, composer)).toBe('Which row?')
    })

    it('keeps the text of a failed edit and reports failures only where they belong', async () => {
      mockListComments.mockImplementation(async id =>
        id === 42 ? [makeComment({ id: 5, body: 'Original' })] : []
      )
      let refuse!: (_reason: unknown) => void
      mockUpdateComment.mockImplementation(() => new Promise((_, reject) => (refuse = reject)))
      const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
      await flushPromises()
      const button = (text: string) => w.findAll('button').find(b => b.text().trim() === text)!
      const failAfterLeaving = async (expected: string) => {
        await w.setProps({ associationId: 43 })
        await flushPromises()
        refuse({ response: { data: { error: { detail: 'Service unavailable' } } } })
        await flushPromises()
        expect(w.find('[role="alert"]').exists()).toBe(false)
        expect(toast.error).toHaveBeenLastCalledWith(
          expect.stringContaining(expected),
          expect.objectContaining({ description: 'Service unavailable' })
        )
        await w.setProps({ associationId: 42 })
        await flushPromises()
      }
      await button('Resolve').trigger('click')
      await failAfterLeaving('not resolved')
      await button('Edit').trigger('click')
      await w.get('textarea[aria-label="Edit comment"]').setValue('Long new text')
      await button('Save').trigger('click')
      await failAfterLeaving('edit was not saved')
      await button('Edit').trigger('click')
      expect(valueOf(w, 'textarea[aria-label="Edit comment"]')).toBe('Long new text')
      // Cancel is the way to drop it
      await button('Cancel').trigger('click')
      await button('Edit').trigger('click')
      expect(valueOf(w, 'textarea[aria-label="Edit comment"]')).toBe('Original')
    })

    it("does not show one association's thread while the next one's loads or fails", async () => {
      mockListComments.mockResolvedValueOnce([makeComment({ id: 5, body: 'Thread on 42' })])
      const w = mount(ReviewCommentsCard, { props: { associationId: 42 } })
      await flushPromises()
      expect(w.text()).toContain('Thread on 42')
      let refuse!: (_reason: unknown) => void
      mockListComments.mockReturnValue(new Promise((_, reject) => (refuse = reject)))
      await w.setProps({ associationId: 43 })
      expect(w.text()).not.toContain('Thread on 42')
      refuse(new Error('offline'))
      await flushPromises()
      expect(w.get('[role="alert"]').text()).toContain('Could not load')
      expect(w.text()).not.toContain('No internal comments yet')
    })
  })
})
