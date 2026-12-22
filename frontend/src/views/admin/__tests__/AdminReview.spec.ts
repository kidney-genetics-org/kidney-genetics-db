/* global HTMLButtonElement, HTMLInputElement, HTMLSelectElement */
import { h } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { AxiosError } from 'axios'
import { TooltipProvider } from '@/components/ui/tooltip'
import AdminStatsCard from '@/components/admin/AdminStatsCard.vue'
import ReviewChip from '@/components/curation/ReviewChip.vue'
import { OntologyTerm } from '@/components/shared'
import AdminReview from '@/views/admin/AdminReview.vue'
import { CLINICAL_GROUP_KEYS, type AdminReviewOverview } from '@/api/reviews'

function makeOverview(overrides: Partial<AdminReviewOverview> = {}): AdminReviewOverview {
  return {
    stats: {
      total_ai_associations: 716,
      total_ai_genes: 648,
      human_reviewed: 42,
      under_discussion: 3,
      open_batches: 5,
      open_genes: 47
    },
    needs_attention: [
      {
        association_id: 101,
        gene_symbol: 'DNAJB11',
        disease_id: 'MONDO:0005308',
        disease_name: 'ciliopathy',
        approval_kind: 'ai',
        approval_model: 'claude-sonnet-4-6',
        human_reviewed_at: null,
        human_reviewer_name: null,
        review_state: 'under_discussion',
        score: 3,
        reviewer_name: 'Cornec-Le Gall',
        comment: 'Disease entity should be split into ADPKD-like subtype',
        reviewed_at: '2026-12-01T10:00:00Z'
      }
    ],
    groups: [
      {
        clinical_group: 'cyst_cilio',
        reviewers: ['Cornec-Le Gall', 'Halbritter'],
        records: 137,
        genes: 131,
        released: 12,
        open_batches: 2,
        unassigned_genes: 20
      },
      {
        clinical_group: 'cakut',
        reviewers: [],
        records: 200,
        genes: 189,
        released: 0,
        open_batches: 0,
        unassigned_genes: 189
      },
      {
        clinical_group: 'neoplasia',
        reviewers: ['Popp'],
        records: 27,
        genes: 27,
        released: 27,
        open_batches: 0,
        unassigned_genes: 0
      }
    ],
    ...overrides
  }
}

vi.mock('@/api/reviews', async importOriginal => {
  const actual = await importOriginal<typeof import('@/api/reviews')>()
  return {
    ...actual,
    reviewsApi: {
      ...actual.reviewsApi,
      getAdminOverview: vi.fn(),
      getFederationStatus: vi.fn(),
      assignNextBatch: vi.fn(),
      inviteReviewer: vi.fn()
    }
  }
})

vi.mock('@/api/admin/reviewAssignments', () => ({
  listOpenAssignments: vi.fn(async () => ({ data: [] })),
  releaseAssignment: vi.fn()
}))

vi.mock('vue-sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }
}))

import { reviewsApi } from '@/api/reviews'
import { toast } from 'vue-sonner'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
)

let wrapper: VueWrapper | undefined

async function mountView() {
  wrapper = mount(() => h(TooltipProvider, () => h(AdminReview)), {
    attachTo: document.body,
    global: {
      stubs: {
        RouterLink: {
          props: ['to'],
          template: '<a :href="typeof to === \'string\' ? to : String(to)"><slot /></a>'
        }
      }
    }
  })
  await flushPromises()
  return wrapper
}

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  document.body.innerHTML = ''
  vi.clearAllMocks()
})

describe('AdminReview', () => {
  it('renders 4 stat cards including Open batches with no kappa/double-review or Export button and no load toast', async () => {
    vi.mocked(reviewsApi.getAdminOverview).mockResolvedValueOnce(makeOverview())
    const w = await mountView()

    const cards = w.findAllComponents(AdminStatsCard)
    expect(cards).toHaveLength(4)
    expect(cards.map(c => c.props('title'))).toEqual([
      'Associations',
      'Human-reviewed',
      'Under discussion',
      'Open batches'
    ])
    expect(cards[0].props('value')).toBe(716)
    expect(cards[0].props('subtitle')).toBe('648 genes, AI-reviewed')
    expect(cards[1].props('value')).toBe(42)
    expect(cards[1].props('subtitle')).toBe('released by an expert')
    expect(cards[2].props('value')).toBe(3)
    expect(cards[2].props('subtitle')).toBe('need a call')
    expect(cards[3].props('value')).toBe(5)
    expect(cards[3].props('subtitle')).toBe('47 genes assigned')

    const text = w.text()
    expect(text).not.toMatch(/double review|kappa|agreement on double/i)
    expect(text).not.toContain('Export reviews')
    expect(text).not.toContain('Idle 14 days')
    expect(text).toContain('Batches hold 10 genes, highest-scoring first')

    expect(toast.success).not.toHaveBeenCalled()
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.info).not.toHaveBeenCalled()
    expect(toast.warning).not.toHaveBeenCalled()
  })

  it('renders Needs attention items with ReviewChip, OntologyTerm, score, comment and Open record link', async () => {
    vi.mocked(reviewsApi.getAdminOverview).mockResolvedValueOnce(makeOverview())
    const w = await mountView()

    const chip = w.findComponent(ReviewChip)
    expect(chip.exists()).toBe(true)
    expect(chip.props('record')).toMatchObject({
      association_id: 101,
      review_state: 'under_discussion'
    })

    const term = w.findComponent(OntologyTerm)
    expect(term.exists()).toBe(true)
    expect(term.props('id')).toBe('MONDO:0005308')
    expect(term.props('name')).toBe('ciliopathy')

    expect(w.get('[data-testid="needs-attention-count"]').text()).toBe('1')
    expect(w.text()).toContain('DNAJB11')
    expect(w.text()).toContain('score 3')
    expect(w.text()).toContain('comment from Cornec-Le Gall')
    expect(w.text()).toContain('Disease entity should be split into ADPKD-like subtype')

    const link = w.find('a[href="/curation/associations/DNAJB11"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toBe('Open record')
  })

  it('renders empty state message when no records need attention', async () => {
    vi.mocked(reviewsApi.getAdminOverview).mockResolvedValueOnce(
      makeOverview({ needs_attention: [] })
    )
    const w = await mountView()

    expect(w.get('[data-testid="needs-attention-count"]').text()).toBe('0')
    expect(w.text()).toContain('No records need attention right now.')
    expect(w.findComponent(OntologyTerm).exists()).toBe(false)
  })

  it('deduplicates repeated reviewer names in the Groups table', async () => {
    vi.mocked(reviewsApi.getAdminOverview).mockResolvedValueOnce(
      makeOverview({
        groups: [
          {
            clinical_group: 'cyst_cilio',
            reviewers: ['Cornec-Le Gall', 'Halbritter', 'Cornec-Le Gall'],
            records: 137,
            genes: 131,
            released: 12,
            open_batches: 2,
            unassigned_genes: 20
          }
        ]
      })
    )
    const w = await mountView()
    const cells = w.findAll('tbody tr')[0]!.findAll('td')
    expect(cells[1]!.text()).toBe('Cornec-Le Gall, Halbritter')
  })

  it('renders Groups table, disables Assign next batch when ineligible, and assigns next batch on click', async () => {
    vi.mocked(reviewsApi.getAdminOverview)
      .mockResolvedValueOnce(makeOverview())
      .mockResolvedValueOnce(makeOverview())
    vi.mocked(reviewsApi.assignNextBatch).mockResolvedValueOnce({
      batch_number: 3,
      clinical_group: 'cyst_cilio',
      reviewer_id: 12,
      reviewer_name: 'Halbritter',
      assigned_count: 10,
      gene_symbols: ['PKD1', 'PKD2'],
      due_at: '2026-12-24T00:00:00Z'
    })

    const w = await mountView()
    const rows = w.findAll('tbody tr')
    expect(rows).toHaveLength(3)

    // Row 0: cyst_cilio (reviewers + unassigned genes -> enabled)
    expect(rows[0].text()).toContain('Cystic and ciliopathy')
    expect(rows[0].text()).toContain('Cornec-Le Gall, Halbritter')
    expect(rows[0].text()).toContain('137')
    expect(rows[0].text()).toContain('131')
    const btn0 = rows[0].find('button')
    expect(btn0.text()).toBe('Assign next batch')
    expect(btn0.attributes('disabled')).toBeUndefined()

    // Row 1: cakut (no reviewers -> disabled + "None invited")
    expect(rows[1].text()).toContain('CAKUT')
    expect(rows[1].text()).toContain('None invited')
    expect(rows[1].find('button').attributes('disabled')).toBeDefined()

    // Row 2: neoplasia (0 unassigned_genes -> disabled)
    expect(rows[2].text()).toContain('Neoplasia')
    expect(rows[2].find('button').attributes('disabled')).toBeDefined()

    await btn0.trigger('click')
    await flushPromises()

    expect(reviewsApi.assignNextBatch).toHaveBeenCalledWith('cyst_cilio')
    expect(toast.success).toHaveBeenCalledWith('Assigned batch 3 (10 genes) to Halbritter.')
    expect(reviewsApi.getAdminOverview).toHaveBeenCalledTimes(2)
  })

  it('shows inline alert when assignNextBatch fails with 409', async () => {
    vi.mocked(reviewsApi.getAdminOverview).mockResolvedValueOnce(makeOverview())
    const conflict = new AxiosError('Conflict', '409', undefined, undefined, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: {} as never,
      data: { detail: 'No unassigned genes remain in this group.' }
    })
    vi.mocked(reviewsApi.assignNextBatch).mockRejectedValueOnce(conflict)

    const w = await mountView()
    const btn0 = w.findAll('tbody tr')[0].find('button')
    await btn0.trigger('click')
    await flushPromises()

    const alert = w.find('[role="alert"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('No unassigned genes remain in this group.')
    expect(toast.success).not.toHaveBeenCalled()
  })

  it('opens Invite reviewer dialog, validates required fields, submits and shows copyable invite_url', async () => {
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true
    })

    vi.mocked(reviewsApi.getAdminOverview)
      .mockResolvedValueOnce(makeOverview())
      .mockResolvedValueOnce(makeOverview())
    vi.mocked(reviewsApi.inviteReviewer).mockResolvedValueOnce({
      user_id: 55,
      email: 'elena@example.org',
      username: 'elena',
      full_name: 'Elena Expert',
      role: 'curator',
      orcid: '0000-0002-1825-0097',
      affiliation: 'Charite',
      clinical_groups: ['cyst_cilio', 'tubulopathy'],
      created: true,
      invite_url: 'https://kgdb.example/reset-password?token=xyz'
    })

    const w = await mountView()

    const openBtn = w.findAll('button').find(b => b.text().includes('Invite reviewer'))!
    await openBtn.trigger('click')
    await flushPromises()

    const dialog = document.body.querySelector('[role="dialog"]')!
    expect(dialog).not.toBeNull()
    expect(dialog.textContent).toContain('Invite reviewer')
    expect(dialog.textContent).toContain('Optional; ISO 7064 checksum validated')
    expect(dialog.querySelectorAll('fieldset input[type="checkbox"]')).toHaveLength(
      CLINICAL_GROUP_KEYS.length
    )

    // Submit empty form -> inline validation error using semantic text-danger token, API not called
    const form = dialog.querySelector('form')!
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await flushPromises()
    const inviteAlert = dialog.querySelector('[role="alert"]')
    expect(inviteAlert?.textContent).toContain('Full name is required.')
    expect(inviteAlert?.classList.contains('text-danger')).toBe(true)
    expect(inviteAlert?.classList.contains('text-destructive')).toBe(false)
    expect(reviewsApi.inviteReviewer).not.toHaveBeenCalled()

    // Fill name & email, but no clinical groups -> inline validation error
    const nameInput = dialog.querySelector('#invite-full-name') as HTMLInputElement
    const emailInput = dialog.querySelector('#invite-email') as HTMLInputElement
    nameInput.value = 'Elena Expert'
    nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    emailInput.value = 'elena@example.org'
    emailInput.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()

    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await flushPromises()
    expect(dialog.querySelector('[role="alert"]')?.textContent).toContain(
      'Select at least one clinical group.'
    )
    expect(reviewsApi.inviteReviewer).not.toHaveBeenCalled()

    // Fill optional fields & check 2 clinical groups
    const orcidInput = dialog.querySelector('#invite-orcid') as HTMLInputElement
    const affiliationInput = dialog.querySelector('#invite-affiliation') as HTMLInputElement
    orcidInput.value = '0000-0002-1825-0097'
    orcidInput.dispatchEvent(new Event('input', { bubbles: true }))
    affiliationInput.value = 'Charite'
    affiliationInput.dispatchEvent(new Event('input', { bubbles: true }))

    const cystCheckbox = dialog.querySelector('#invite-group-cyst_cilio') as HTMLInputElement
    const tubCheckbox = dialog.querySelector('#invite-group-tubulopathy') as HTMLInputElement
    cystCheckbox.click()
    tubCheckbox.click()
    await flushPromises()

    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await flushPromises()

    expect(reviewsApi.inviteReviewer).toHaveBeenCalledWith({
      full_name: 'Elena Expert',
      email: 'elena@example.org',
      orcid: '0000-0002-1825-0097',
      affiliation: 'Charite',
      clinical_groups: ['cyst_cilio', 'tubulopathy']
    })
    expect(reviewsApi.getAdminOverview).toHaveBeenCalledTimes(2)

    const callout = document.body.querySelector('[data-testid="invite-url-callout"]')
    expect(callout).not.toBeNull()
    const urlInput = callout!.querySelector('input[aria-label="Invite link"]') as HTMLInputElement
    expect(urlInput.value).toBe('https://kgdb.example/reset-password?token=xyz')

    const copyBtn = [...callout!.querySelectorAll('button')].find(b =>
      b.textContent?.includes('Copy')
    ) as HTMLButtonElement
    copyBtn.click()
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('https://kgdb.example/reset-password?token=xyz')
    expect(copyBtn.textContent).toContain('Copied')
  })

  it('closes Invite dialog with success toast when SMTP sends email (invite_url is null)', async () => {
    vi.mocked(reviewsApi.getAdminOverview)
      .mockResolvedValueOnce(makeOverview())
      .mockResolvedValueOnce(makeOverview())
    vi.mocked(reviewsApi.inviteReviewer).mockResolvedValueOnce({
      user_id: 56,
      email: 'smtp@example.org',
      username: 'smtp',
      full_name: 'Smtp Reviewer',
      role: 'curator',
      orcid: null,
      affiliation: null,
      clinical_groups: ['cakut'],
      created: true,
      invite_url: null
    })

    const w = await mountView()
    await w
      .findAll('button')
      .find(b => b.text().includes('Invite reviewer'))!
      .trigger('click')
    await flushPromises()

    const dialog = document.body.querySelector('[role="dialog"]')!
    const nameInput = dialog.querySelector('#invite-full-name') as HTMLInputElement
    const emailInput = dialog.querySelector('#invite-email') as HTMLInputElement
    nameInput.value = 'Smtp Reviewer'
    nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    emailInput.value = 'smtp@example.org'
    emailInput.dispatchEvent(new Event('input', { bubbles: true }))
    ;(dialog.querySelector('#invite-group-cakut') as HTMLInputElement).click()
    await flushPromises()

    dialog
      .querySelector('form')!
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await flushPromises()

    expect(toast.success).toHaveBeenCalledWith('Invitation sent to smtp@example.org.')
    expect(document.body.querySelector('[role="dialog"]')).toBeNull()
  })

  it('shows error state with Retry on load failure and fires no toast', async () => {
    vi.mocked(reviewsApi.getAdminOverview)
      .mockRejectedValueOnce(new Error('Network down'))
      .mockResolvedValueOnce(makeOverview())

    const w = await mountView()

    expect(w.find('[role="alert"]').exists()).toBe(true)
    expect(w.text()).toContain('Could not load expert review overview')
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.success).not.toHaveBeenCalled()

    const retryBtn = w.findAll('button').find(b => b.text().includes('Retry'))!
    await retryBtn.trigger('click')
    await flushPromises()

    expect(reviewsApi.getAdminOverview).toHaveBeenCalledTimes(2)
    expect(w.findAllComponents(AdminStatsCard)).toHaveLength(4)
  })

  it('toggles Gene Curator provisioning in Invite dialog, sends provision_gene_curator and shows copyable setup URL', async () => {
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true
    })

    vi.mocked(reviewsApi.getAdminOverview)
      .mockResolvedValueOnce(makeOverview())
      .mockResolvedValueOnce(makeOverview())
    vi.mocked(reviewsApi.getFederationStatus).mockResolvedValue({
      oauth_enabled: false,
      provisioning_enabled: false,
      comment_sync_enabled: false,
      gene_curator_url: null
    })
    vi.mocked(reviewsApi.inviteReviewer).mockResolvedValueOnce({
      user_id: 57,
      email: 'gc-reviewer@example.org',
      username: 'gcreviewer',
      full_name: 'GC Reviewer',
      role: 'curator',
      orcid: null,
      affiliation: null,
      clinical_groups: ['cyst_cilio'],
      created: true,
      invite_url: 'https://kgdb.example/reset-password?token=kgdb123',
      gene_curator_status: 'provisioned',
      gene_curator_user_id: 'gc-u-99',
      gene_curator_setup_url: 'https://gc.example/set-password?token=gc456',
      gene_curator_detail: null
    })

    const w = await mountView()
    await w
      .findAll('button')
      .find(b => b.text().includes('Invite reviewer'))!
      .trigger('click')
    await flushPromises()

    const dialog = document.body.querySelector('[role="dialog"]')!
    const nameInput = dialog.querySelector('#invite-full-name') as HTMLInputElement
    const emailInput = dialog.querySelector('#invite-email') as HTMLInputElement
    nameInput.value = 'GC Reviewer'
    nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    emailInput.value = 'gc-reviewer@example.org'
    emailInput.dispatchEvent(new Event('input', { bubbles: true }))
    ;(dialog.querySelector('#invite-group-cyst_cilio') as HTMLInputElement).click()

    const gcCheckbox = dialog.querySelector('#invite-provision-gc') as HTMLInputElement
    expect(dialog.textContent).toContain('Also create or link Gene Curator account')
    gcCheckbox.click()
    await flushPromises()

    expect(dialog.textContent).toContain(
      'Server Gene Curator provisioning env vars are not set yet'
    )
    const roleSelect = dialog.querySelector('#invite-gc-role') as HTMLSelectElement
    expect(roleSelect.value).toBe('reviewer')
    roleSelect.value = 'curator'
    roleSelect.dispatchEvent(new Event('change', { bubbles: true }))
    await flushPromises()

    dialog
      .querySelector('form')!
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await flushPromises()

    expect(reviewsApi.inviteReviewer).toHaveBeenCalledWith({
      full_name: 'GC Reviewer',
      email: 'gc-reviewer@example.org',
      orcid: null,
      affiliation: null,
      clinical_groups: ['cyst_cilio'],
      provision_gene_curator: true,
      gene_curator_role: 'curator'
    })

    const gcCard = document.body.querySelector('[data-testid="gc-provision-status"]')!
    expect(gcCard).not.toBeNull()
    expect(gcCard.textContent).toContain('Gene Curator account created & linked')

    const gcUrlInput = gcCard.querySelector(
      'input[aria-label="Gene Curator set-password link"]'
    ) as HTMLInputElement
    expect(gcUrlInput.value).toBe('https://gc.example/set-password?token=gc456')

    const copyBtn = [...gcCard.querySelectorAll('button')].find(b =>
      b.textContent?.includes('Copy')
    ) as HTMLButtonElement
    copyBtn.click()
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('https://gc.example/set-password?token=gc456')
    expect(copyBtn.textContent).toContain('Copied')
  })

  it('warns when the invited person still has to link the Gene Curator account', async () => {
    const detail = 'It is not linked to KGDB yet: they link it from their profile.'
    vi.mocked(reviewsApi.getAdminOverview).mockResolvedValue(makeOverview())
    vi.mocked(reviewsApi.inviteReviewer).mockResolvedValueOnce({
      user_id: 57,
      email: 'gc-reviewer@example.org',
      username: 'gcreviewer',
      full_name: 'GC Reviewer',
      role: 'reviewer',
      orcid: null,
      affiliation: null,
      clinical_groups: [],
      created: true,
      invite_url: null,
      gene_curator_status: 'link_required',
      gene_curator_user_id: null,
      gene_curator_setup_url: null,
      gene_curator_detail: detail
    } as never)
    const w = await mountView()
    await w
      .findAll('button')
      .find(b => b.text().includes('Invite reviewer'))!
      .trigger('click')
    await flushPromises()
    const dialog = document.body.querySelector('[role="dialog"]')!
    for (const [id, value] of [
      ['#invite-full-name', 'GC Reviewer'],
      ['#invite-email', 'gc-reviewer@example.org']
    ] as const) {
      const input = dialog.querySelector(id) as HTMLInputElement
      input.value = value
      input.dispatchEvent(new Event('input', { bubbles: true }))
    }
    ;(dialog.querySelector('#invite-group-cyst_cilio') as HTMLInputElement).click()
    await flushPromises()
    dialog
      .querySelector('form')!
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await flushPromises()

    const result = document.body.querySelector('[data-testid="gc-provision-status"]')!
    expect(result.getAttribute('role')).toBe('alert')
    expect(result.className).toContain('warning')
    expect(result.textContent).toContain('Action needed')
    expect(result.textContent).toContain(detail)
  })
})
