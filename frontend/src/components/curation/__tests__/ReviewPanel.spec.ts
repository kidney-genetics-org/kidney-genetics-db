import { describe, it, expect, vi, beforeEach } from 'vitest'
import { h, ref } from 'vue'
import { RouterLinkStub, flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { TooltipProvider } from '@/components/ui/tooltip'
import type { Association } from '@/api/curation'
import {
  QUICK_COMMENT_TEMPLATES,
  REVIEW_CHECK_ITEMS,
  SCORE_ANCHORS,
  reviewsApi
} from '@/api/reviews'
import ReviewPanel from '@/components/curation/ReviewPanel.vue'
import { useAuthStore } from '@/stores/auth'
import { useReviewDraftsStore } from '@/stores/reviewDrafts'
import type { User } from '@/types/auth'

vi.mock('@/api/reviews', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/reviews')>()),
  reviewsApi: {
    submitReview: vi.fn()
  }
}))

const mockSubmit = vi.mocked(reviewsApi.submitReview)

const ASSOCIATION = {
  id: 42,
  gene_id: 7,
  gene_symbol: 'GANAB',
  disease_id: 'MONDO:0010916',
  disease_name: 'polycystic kidney disease 3 with or without polycystic liver disease',
  relationship_type: 'mendelian',
  evidence_strength: 'Definitive',
  moi: 'HP:0000006',
  moi_label: 'Autosomal dominant inheritance',
  citations: ['PMID:27259053'],
  evidence_summary: 'GANAB encodes glucosidase II alpha subunit.',
  status: 'published',
  approval_kind: 'ai',
  approval_model: 'claude-opus-5-5',
  human_reviewed_at: null,
  human_reviewer_name: null,
  review_state: 'in_review',
  curator_id: 1,
  reviewer_id: null,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-12-01T12:00:00Z',
  submitted_at: null,
  reviewed_at: null,
  published_at: '2026-11-01T00:00:00Z'
} as Association

const ASSOCIATION_2 = {
  ...ASSOCIATION,
  id: 43,
  disease_id: 'MONDO:0011223',
  disease_name: 'polycystic liver disease 3 with or without kidney cysts'
} as Association

const mountPanel = (props: Record<string, unknown> = {}, user: Partial<User> | null = null) => {
  const pinia = createPinia()
  if (user) {
    const auth = useAuthStore(pinia)
    auth.user = {
      id: 9,
      email: 'reviewer@example.org',
      username: 'dr_nephro',
      full_name: 'Dr. Alice Nephro',
      orcid: '0000-0002-1825-0097',
      display_consent: true,
      role: 'reviewer',
      is_active: true,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
      ...user
    }
  }
  return mount(
    {
      render: () =>
        h(TooltipProvider, () =>
          h(ReviewPanel, {
            association: ASSOCIATION,
            ...props
          })
        )
    },
    {
      attachTo: document.body,
      global: {
        plugins: [pinia],
        stubs: {
          RouterLink: RouterLinkStub
        }
      }
    }
  )
}

describe('ReviewPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    document.body.innerHTML = ''
  })

  it('renders the 6 review checks and 0-10 agreement radiogroup with anchor text and keyboard navigation', async () => {
    const w = mountPanel()
    const checkboxes = w.findAll('input[type="checkbox"]')
    expect(checkboxes).toHaveLength(6)
    for (const item of REVIEW_CHECK_ITEMS) {
      expect(w.text()).toContain(item.label)
    }

    const group = w.get('[role="radiogroup"][aria-label="Agreement from 0 to 10"]')
    const radios = group.findAll('[role="radio"]')
    expect(radios).toHaveLength(11)
    expect(w.text()).toContain('Select a score from 0 to 10')

    await radios[5]!.trigger('click')
    expect(radios[5]!.attributes('aria-checked')).toBe('true')
    expect(w.text()).toContain(`5/10`)
    expect(w.text()).toContain(SCORE_ANCHORS[5])

    await radios[5]!.trigger('keydown', { key: 'ArrowRight' })
    expect(radios[6]!.attributes('aria-checked')).toBe('true')
    expect(w.text()).toContain(`6/10`)
    expect(w.text()).toContain(SCORE_ANCHORS[6])

    await radios[6]!.trigger('keydown', { key: 'ArrowLeft' })
    expect(radios[5]!.attributes('aria-checked')).toBe('true')
    w.unmount()
  })

  it('disables Release with a reason below 7 and enables it at 7 or above', async () => {
    const w = mountPanel()
    const findReleaseBtn = () => w.findAll('button').find(b => b.text().startsWith('Release'))!

    expect(findReleaseBtn().text()).toContain('Release (needs 7 or more)')
    expect(findReleaseBtn().attributes('disabled')).toBeDefined()

    const radios = w.findAll('[role="radio"]')
    await radios[6]!.trigger('click')
    expect(findReleaseBtn().text()).toContain('Release (needs 7 or more)')
    expect(findReleaseBtn().attributes('disabled')).toBeDefined()

    await radios[7]!.trigger('click')
    expect(findReleaseBtn().text().trim()).toBe('Release')
    expect(findReleaseBtn().attributes('disabled')).toBeUndefined()
    w.unmount()
  })

  it('requires a comment for minor edits, discuss, and outside expertise', async () => {
    const w = mountPanel()
    const radios = w.findAll('[role="radio"]')
    await radios[8]!.trigger('click')

    for (const label of [
      'Release after minor edits',
      'Do not release: discuss',
      'Outside my expertise'
    ]) {
      const btn = w.findAll('button').find(b => b.text().includes(label))!
      await btn.trigger('click')
      const alert = w.find('[role="alert"]')
      expect(alert.exists()).toBe(true)
      expect(alert.text()).toContain('Please add a comment before submitting this decision.')
      expect(mockSubmit).not.toHaveBeenCalled()
    }
    w.unmount()
  })

  it('submits release payload and emits submitted event', async () => {
    const response = {
      id: 100,
      association_id: 42,
      assignment_id: 5,
      score: 9,
      decision: 'release' as const,
      comment: null,
      checks: {
        entity: true,
        lumping_splitting: true,
        evidence: false,
        classification: false,
        kidney_phenotype: false,
        summary: false
      },
      time_spent_seconds: 12,
      created_at: '2026-12-03T19:00:00Z',
      association_updated_at: '2026-12-03T19:00:00Z',
      review_state: null,
      human_reviewed_at: '2026-12-03T19:00:00Z',
      assignment_state: 'completed' as const
    }
    mockSubmit.mockResolvedValueOnce(response)

    const w = mountPanel()
    const checkboxes = w.findAll('input[type="checkbox"]')
    await checkboxes[0]!.setValue(true)
    await checkboxes[1]!.setValue(true)
    await w.findAll('[role="radio"]')[9]!.trigger('click')

    const releaseBtn = w.findAll('button').find(b => b.text().trim() === 'Release')!
    await releaseBtn.trigger('click')
    await flushPromises()

    expect(mockSubmit).toHaveBeenCalledWith(
      42,
      expect.objectContaining({
        expected_updated_at: '2026-12-01T12:00:00Z',
        checks: {
          entity: true,
          lumping_splitting: true,
          evidence: false,
          classification: false,
          kidney_phenotype: false,
          summary: false
        },
        score: 9,
        decision: 'release',
        comment: null,
        time_spent_seconds: expect.any(Number)
      })
    )
    const panel = w.getComponent(ReviewPanel)
    expect(panel.emitted('submitted')).toEqual([[response]])
    w.unmount()
  })

  it('shows a 409 stale-record alert with a Reload record button emitting reload', async () => {
    mockSubmit.mockRejectedValueOnce({ response: { status: 409 } })

    const w = mountPanel()
    await w.findAll('[role="radio"]')[8]!.trigger('click')
    const releaseBtn = w.findAll('button').find(b => b.text().trim() === 'Release')!
    await releaseBtn.trigger('click')
    await flushPromises()

    const alert = w.get('[role="alert"]')
    expect(alert.text()).toContain('changed since you loaded it')
    const reloadBtn = alert.findAll('button').find(b => b.text().includes('Reload record'))!
    await reloadBtn.trigger('click')

    expect(w.getComponent(ReviewPanel).emitted('reload')).toEqual([[]])
    w.unmount()
  })

  it('renders a read-only summary when the reviewer already submitted for this association', () => {
    const w = mountPanel({
      association: {
        ...ASSOCIATION,
        human_reviewed_at: '2026-12-03T19:00:00Z',
        review_state: null
      },
      existingReview: {
        id: 100,
        association_id: 42,
        checks: {
          entity: true,
          lumping_splitting: true,
          evidence: true,
          classification: true,
          kidney_phenotype: true,
          summary: true
        },
        score: 9,
        decision: 'release',
        comment: 'Looks accurate.',
        created_at: '2026-12-03T19:00:00Z'
      }
    })
    expect(w.find('[data-testid="existing-review-summary"]').exists()).toBe(true)
    expect(w.text()).toContain('Released')
    expect(w.text()).toContain('9/10')
    expect(w.text()).toContain('Looks accurate.')
    expect(w.find('[role="radiogroup"]').exists()).toBe(false)
    expect(w.text()).not.toContain('Next gene in batch')
    w.unmount()
  })

  describe('changing a submitted review', () => {
    const decided = (review: Record<string, unknown> = {}) => ({
      association: { ...ASSOCIATION, review_state: 'under_discussion' },
      assignmentState: 'completed',
      existingReview: {
        id: 100,
        association_id: 42,
        checks: {
          entity: true,
          lumping_splitting: false,
          evidence: true,
          classification: true,
          kidney_phenotype: true,
          summary: true
        },
        score: 8,
        decision: 'do_not_release',
        comment: 'Needs discussion.',
        created_at: '2026-12-03T19:00:00Z',
        revision_blocked: null,
        ...review
      }
    })
    const button = (w: ReturnType<typeof mountPanel>, label: string) =>
      w.findAll('button').find(b => b.text() === label)

    it('opens the form with the earlier input and submits it for the loaded version', async () => {
      const w = mountPanel(decided())
      await button(w, 'Change my review')!.trigger('click')

      expect(w.find('[data-testid="existing-review-summary"]').exists()).toBe(false)
      expect(w.findAll('input:checked')).toHaveLength(5)
      expect(w.get('[role="radio"][aria-checked="true"]').text()).toBe('8')
      expect(w.get('#review-comment').element).toHaveProperty('value', 'Needs discussion.')
      expect(button(w, 'Outside my expertise')).toBeUndefined()

      mockSubmit.mockResolvedValueOnce({} as Awaited<ReturnType<typeof mockSubmit>>)
      await button(w, 'Release')!.trigger('click')
      await flushPromises()
      expect(mockSubmit).toHaveBeenCalledWith(
        42,
        expect.objectContaining({
          expected_updated_at: ASSOCIATION.updated_at,
          decision: 'release',
          score: 8
        })
      )
      expect(w.find('[data-testid="existing-review-summary"]').exists()).toBe(true)
      w.unmount()
    })

    /** The dialog is teleported to the body; its focus handling uses timers */
    const settle = async () => {
      await flushPromises()
      await new Promise(resolve => setTimeout(resolve, 20))
    }
    const dialog = () => document.querySelector('[role="alertdialog"]')
    const choose = async (label: string) => {
      const choice = [...dialog()!.querySelectorAll('button')].find(
        b => b.textContent?.trim() === label
      )!
      choice.focus()
      choice.click()
      await settle()
    }

    it('focuses the notice that names the verdict in force, not a control', async () => {
      const w = mountPanel(decided({ decision: 'release_minor_edits' }))
      await button(w, 'Change my review')!.trigger('click')
      await flushPromises()
      const notice = w.get('[data-testid="revision-notice"]')
      expect(document.activeElement).toBe(notice.element)
      expect(notice.text()).toContain(
        'You are changing your submitted review (Release after minor edits, 8/10). It stays in force until you submit again.'
      )
      w.unmount()
    })

    it('leaves a missing score out of the notice', async () => {
      const w = mountPanel(decided({ score: null }))
      await button(w, 'Change my review')!.trigger('click')
      expect(w.get('[data-testid="revision-notice"]').text()).toContain(
        'review (Do not release: discuss). It stays'
      )
      w.unmount()
    })

    it.each([
      ['checks', { checks: { ...decided().existingReview.checks, lumping_splitting: true } }],
      ['score', { score: 3 }],
      ['comment', { comment: 'Changed my mind.' }],
      ['nothing', {}]
    ])('says on the summary whether a stored draft differs: %s', async (name, change) => {
      const w = mountPanel(decided())
      const { checks, score, comment } = decided().existingReview
      useReviewDraftsStore().saveReviewDraft(42, {
        checks,
        score,
        comment,
        recordVersion: ASSOCIATION.updated_at,
        ...change
      })
      await flushPromises()
      const differs = name !== 'nothing'
      expect(w.text().includes('You have an unsent change.')).toBe(differs)
      expect(Boolean(button(w, 'Continue my change'))).toBe(differs)
      expect(Boolean(button(w, 'Change my review'))).toBe(!differs)
      w.unmount()
    })

    it('cancels at once when nothing differs', async () => {
      const w = mountPanel(decided())
      await button(w, 'Change my review')!.trigger('click')
      await button(w, 'Cancel')!.trigger('click')
      await settle()
      expect(dialog()).toBeNull()
      expect(document.activeElement).toBe(w.get('[data-testid="existing-review-summary"]').element)
      w.unmount()
    })

    it('asks before Cancel drops edits, and keeps them on Keep editing', async () => {
      const w = mountPanel(decided())
      await button(w, 'Change my review')!.trigger('click')
      await w.get('#review-comment').setValue('Changed my mind.')
      const cancel = button(w, 'Cancel')!
      cancel.element.focus()
      await cancel.trigger('click')
      await settle()
      expect(dialog()!.textContent).toContain('Discard your changes?')
      expect(dialog()!.textContent).toContain('Your submitted review stays as it is.')

      await choose('Keep editing')
      expect(dialog()).toBeNull()
      expect(w.get('#review-comment').element).toHaveProperty('value', 'Changed my mind.')
      expect(document.activeElement).toBe(cancel.element)
      w.unmount()
    })

    it('goes back to the submitted review on Discard changes and drops the changes', async () => {
      const w = mountPanel(decided())
      await button(w, 'Change my review')!.trigger('click')
      await w.get('#review-comment').setValue('Changed my mind.')
      const cancel = button(w, 'Cancel')!
      cancel.element.focus()
      await cancel.trigger('click')
      await settle()
      await choose('Discard changes')
      expect(dialog()).toBeNull()
      const summary = w.get('[data-testid="existing-review-summary"]')
      expect(summary.text()).toContain('Needs discussion.')
      expect(document.activeElement).toBe(summary.element)
      await button(w, 'Change my review')!.trigger('click')
      expect(w.get('#review-comment').element).toHaveProperty('value', 'Needs discussion.')
      expect(mockSubmit).not.toHaveBeenCalled()
      w.unmount()
    })

    it('says why a review can no longer be changed', () => {
      const w = mountPanel(decided({ revision_blocked: 'a curator has confirmed this record' }))
      expect(button(w, 'Change my review')).toBeUndefined()
      expect(w.get('[data-testid="revision-blocked"]').text()).toContain(
        'can no longer be changed: a curator has confirmed this record.'
      )
      w.unmount()
    })
  })

  it('tells apart two associations with the same disease name in the picker', () => {
    const w = mountPanel({
      associations: [
        ASSOCIATION,
        {
          ...ASSOCIATION,
          id: 43,
          relationship_type: 'susceptibility',
          risk_allele: 'CFH-H3 haplotype',
          evidence_strength: 'Likely association'
        }
      ]
    })
    const [mendelian, susceptibility] = w
      .findAll('button')
      .filter(b => b.text().includes(ASSOCIATION.disease_name))
    expect(mendelian!.text()).toContain('Mendelian · Definitive')
    expect(susceptibility!.text()).toContain(
      'Susceptibility · CFH-H3 haplotype · Likely association'
    )
    w.unmount()
  })

  it('toggles the inline rubric box with agreement bands and link to the reviewer guide', async () => {
    const w = mountPanel()
    const toggle = w.findAll('button').find(b => b.text().includes('Rubric'))!
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(w.find('[data-testid="review-rubric-box"]').exists()).toBe(false)

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    const box = w.get('[data-testid="review-rubric-box"]')
    expect(box.text()).toContain('0–3')
    expect(box.text()).toContain('4–6')
    expect(box.text()).toContain('7–10')
    expect(box.text()).toContain('Full reviewer guide')
    const guideLink = box.getComponent(RouterLinkStub)
    expect(guideLink.props('to')).toBe('/curation/guide')

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(w.find('[data-testid="review-rubric-box"]').exists()).toBe(false)
    w.unmount()
  })

  it('supports Check all 6 / Clear toggle and renders help triggers for every check', async () => {
    const w = mountPanel()
    const checkboxes = w.findAll('input[type="checkbox"]')
    for (const item of REVIEW_CHECK_ITEMS) {
      expect(item.help.length).toBeGreaterThan(10)
      expect(w.find(`button[aria-label="Help: ${item.label}"]`).exists()).toBe(true)
    }

    const checkAllBtn = w.findAll('button').find(b => b.text().trim() === 'Check all 6')!
    await checkAllBtn.trigger('click')
    for (const cb of checkboxes) {
      expect((cb.element as { checked: boolean }).checked).toBe(true)
    }
    expect(checkAllBtn.text().trim()).toBe('Clear')

    await checkAllBtn.trigger('click')
    for (const cb of checkboxes) {
      expect((cb.element as { checked: boolean }).checked).toBe(false)
    }
    expect(checkAllBtn.text().trim()).toBe('Check all 6')
    w.unmount()
  })

  it('inserts quick comment templates into #review-comment and focuses it', async () => {
    const w = mountPanel()
    const textarea = w.get('#review-comment')
    const firstTpl = QUICK_COMMENT_TEMPLATES[0]!
    const secondTpl = QUICK_COMMENT_TEMPLATES[1]!

    const firstBtn = w.findAll('button').find(b => b.text().trim() === firstTpl)!
    await firstBtn.trigger('click')
    expect((textarea.element as { value: string }).value).toBe(firstTpl)
    expect(document.activeElement).toBe(textarea.element)

    const secondBtn = w.findAll('button').find(b => b.text().trim() === secondTpl)!
    await secondBtn.trigger('click')
    expect((textarea.element as { value: string }).value).toBe(`${firstTpl}\n${secondTpl}`)
    w.unmount()
  })

  it('renders Next gene in batch CTA in existing review summary when nextGeneSymbol is provided', () => {
    const w = mountPanel({
      association: {
        ...ASSOCIATION,
        human_reviewed_at: '2026-12-03T19:00:00Z',
        review_state: null
      },
      existingReview: {
        id: 100,
        association_id: 42,
        checks: {
          entity: true,
          lumping_splitting: true,
          evidence: true,
          classification: true,
          kidney_phenotype: true,
          summary: true
        },
        score: 9,
        decision: 'release',
        comment: null,
        created_at: '2026-12-03T19:00:00Z'
      },
      nextGeneSymbol: 'PKD1'
    })
    const summary = w.get('[data-testid="existing-review-summary"]')
    const link = summary.getComponent(RouterLinkStub)
    expect(link.props('to')).toBe('/curation/associations/PKD1')
    expect(link.text()).toContain('Next gene in batch (PKD1)')
    w.unmount()
  })

  it('differentiates score anchors 6 and 7 across the release gate', async () => {
    expect(SCORE_ANCHORS[6]).toBe(
      'Same class; substantive evidence or point corrections needed before release'
    )
    expect(SCORE_ANCHORS[7]).toBe('Same class; acceptable for release with minor evidence notes')
    expect(SCORE_ANCHORS[6]).not.toBe(SCORE_ANCHORS[7])

    const w = mountPanel()
    const radios = w.findAll('[role="radio"]')
    await radios[6]!.trigger('click')
    expect(w.text()).toContain(SCORE_ANCHORS[6])

    await radios[7]!.trigger('click')
    expect(w.text()).toContain(SCORE_ANCHORS[7])
    w.unmount()
  })

  it('renders #review-panel with pinned decision footer, live privacy/credit line, and size-6 help triggers', () => {
    const wOn = mountPanel(
      {},
      {
        full_name: 'Dr. Alice Nephro',
        orcid: '0000-0002-1825-0097',
        display_consent: true
      }
    )
    const aside = wOn.get('aside#review-panel')
    expect(aside.classes()).toContain('scroll-mt-20')

    const group = wOn.get('[role="radiogroup"][aria-label="Agreement from 0 to 10"]')
    expect(group.classes()).toContain('grid-cols-6')
    expect(group.classes()).toContain('sm:grid-cols-11')

    const firstHelp = wOn.get(`button[aria-label="Help: ${REVIEW_CHECK_ITEMS[0]!.label}"]`)
    expect(firstHelp.classes()).toContain('size-6')

    const footer = wOn.get('[data-testid="review-decision-footer"]')
    expect(footer.classes()).toContain('sticky')
    expect(footer.classes()).toContain('bottom-0')

    const privacyOn = footer.get('[data-testid="review-privacy-credit"]')
    expect(privacyOn.text()).toContain('Score & comments stay internal · Public credit:')
    expect(privacyOn.text()).toContain('On (Dr. Alice Nephro · 0000-0002-1825-0097)')
    const changeLink = privacyOn.getComponent(RouterLinkStub)
    expect(changeLink.props('to')).toBe('/profile')
    expect(changeLink.text()).toBe('Change')
    wOn.unmount()

    const wOff = mountPanel(
      {},
      {
        full_name: 'Dr. Alice Nephro',
        orcid: '0000-0002-1825-0097',
        display_consent: false
      }
    )
    const privacyOff = wOff.get('[data-testid="review-privacy-credit"]')
    expect(privacyOff.text()).toContain('Score & comments stay internal · Public credit:')
    expect(privacyOff.text()).toContain('Off (anonymous)')
    wOff.unmount()
  })

  it('preserves unsaved drafts when switching associations and clears the draft after submit', async () => {
    const currentAssociation = ref<Association>(ASSOCIATION)
    const pinia = createPinia()
    const w = mount(
      {
        setup() {
          return () =>
            h(TooltipProvider, () =>
              h(ReviewPanel, {
                association: currentAssociation.value,
                associations: [ASSOCIATION, ASSOCIATION_2]
              })
            )
        }
      },
      {
        attachTo: document.body,
        global: {
          plugins: [pinia],
          stubs: {
            RouterLink: RouterLinkStub
          }
        }
      }
    )

    // Fill draft on association 42
    await w.findAll('input[type="checkbox"]')[0]!.setValue(true)
    await w.findAll('[role="radio"]')[8]!.trigger('click')
    await w.get('#review-comment').setValue('Draft note for assoc 42')

    // Switch to association 43 -> blank form
    currentAssociation.value = ASSOCIATION_2
    await flushPromises()
    expect((w.findAll('input[type="checkbox"]')[0]!.element as { checked: boolean }).checked).toBe(
      false
    )
    expect(w.findAll('[role="radio"]')[8]!.attributes('aria-checked')).toBe('false')
    expect((w.get('#review-comment').element as { value: string }).value).toBe('')

    // Enter draft on association 43
    await w.findAll('[role="radio"]')[5]!.trigger('click')
    await w.get('#review-comment').setValue('Draft note for assoc 43')

    // Switch back to association 42 -> draft restored
    currentAssociation.value = ASSOCIATION
    await flushPromises()
    expect((w.findAll('input[type="checkbox"]')[0]!.element as { checked: boolean }).checked).toBe(
      true
    )
    expect(w.findAll('[role="radio"]')[8]!.attributes('aria-checked')).toBe('true')
    expect((w.get('#review-comment').element as { value: string }).value).toBe(
      'Draft note for assoc 42'
    )

    // Submit association 42 -> clears its draft
    mockSubmit.mockResolvedValueOnce({
      id: 101,
      association_id: 42,
      assignment_id: 5,
      score: 8,
      decision: 'release',
      comment: 'Draft note for assoc 42',
      checks: {
        entity: true,
        lumping_splitting: false,
        evidence: false,
        classification: false,
        kidney_phenotype: false,
        summary: false
      },
      time_spent_seconds: 15,
      created_at: '2026-12-04T08:00:00Z',
      association_updated_at: '2026-12-04T08:00:00Z',
      review_state: null,
      human_reviewed_at: '2026-12-04T08:00:00Z',
      assignment_state: 'assigned'
    })
    const releaseBtn = w.findAll('button').find(b => b.text().trim() === 'Release')!
    await releaseBtn.trigger('click')
    await flushPromises()

    // Switch to 43 -> 43 draft still intact
    currentAssociation.value = ASSOCIATION_2
    await flushPromises()
    expect(w.findAll('[role="radio"]')[5]!.attributes('aria-checked')).toBe('true')
    expect((w.get('#review-comment').element as { value: string }).value).toBe(
      'Draft note for assoc 43'
    )

    // Switch back to 42 -> draft was cleared on submit
    currentAssociation.value = ASSOCIATION
    await flushPromises()
    expect((w.findAll('input[type="checkbox"]')[0]!.element as { checked: boolean }).checked).toBe(
      false
    )
    expect(w.findAll('[role="radio"]')[8]!.attributes('aria-checked')).toBe('false')
    expect((w.get('#review-comment').element as { value: string }).value).toBe('')
    w.unmount()
  })
})
