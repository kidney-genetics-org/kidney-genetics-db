import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { h } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { TooltipProvider } from '@/components/ui/tooltip'
import type { MyQueueResponse } from '@/api/reviews'
import type { User, UserRole } from '@/types/auth'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

vi.mock('@/api/reviews', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/reviews')>()),
  reviewsApi: {
    getMyQueue: vi.fn(),
    getOpenCount: vi.fn(),
    pullNextBatch: vi.fn()
  }
}))

vi.mock('@/api/auth', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  updateProfile: vi.fn(),
  getLinkedIdentities: vi.fn().mockResolvedValue([]),
  getOAuthProviders: vi.fn().mockResolvedValue([])
}))

vi.mock('@/composables/useVideos', async importOriginal => {
  const actual = await importOriginal<typeof import('@/composables/useVideos')>()
  return {
    ...actual,
    loadVideos: vi.fn().mockResolvedValue(undefined)
  }
})

import { reviewsApi } from '@/api/reviews'
import * as authApi from '@/api/auth'
import { resetVideos, useVideos } from '@/composables/useVideos'
import { useAuthStore } from '@/stores/auth'
import MyReviews from '@/views/MyReviews.vue'
import AppHeader from '@/layouts/AppHeader.vue'
import Profile from '@/views/Profile.vue'

const mockedReviewsApi = vi.mocked(reviewsApi)
const mockedAuthApi = vi.mocked(authApi)

let wrapper: VueWrapper | undefined

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  document.body.innerHTML = ''
  localStorage.removeItem('kgdb-reviews-onboarding-dismissed')
  resetVideos()
})

function makeUser(role: UserRole, overrides: Partial<User> = {}): User {
  return {
    id: 1,
    email: 'reviewer@example.org',
    username: 'ecornec',
    full_name: 'E. Cornec-Le Gall',
    orcid: '0000-0002-1234-5678',
    affiliation: 'CHU Brest',
    display_consent: false,
    clinical_groups: ['cyst_cilio'],
    role,
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides
  }
}

const SAMPLE_QUEUE: MyQueueResponse = {
  batch_number: 1,
  clinical_group: 'cyst_cilio',
  total_genes: 10,
  done_genes: 3,
  open_genes: 7,
  can_pull_next: false,
  available_groups: ['cyst_cilio'],
  earlier_rows: [],
  rows: [
    {
      assignment_id: 11,
      gene_id: 101,
      gene_symbol: 'DNAJB11',
      state: 'completed',
      assigned_at: '2026-12-01T10:00:00Z',
      due_at: '2026-12-15T10:00:00Z',
      completed_at: '2026-12-02T12:00:00Z',
      associations: [
        {
          association_id: 201,
          disease_id: 'MONDO:0004691',
          disease_name: 'autosomal dominant polycystic kidney disease',
          relationship_type: 'mendelian',
          evidence_strength: 'Definitive',
          approval_kind: 'ai',
          approval_model: 'gpt-5',
          human_reviewed_at: '2026-12-02T12:00:00Z',
          human_reviewer_name: 'E. Cornec-Le Gall',
          review_state: null,
          your_score: 9,
          your_decision: 'release'
        },
        {
          association_id: 202,
          disease_id: 'MONDO:0005308',
          disease_name: 'ciliopathy',
          relationship_type: 'mendelian',
          evidence_strength: 'Limited',
          approval_kind: 'ai',
          approval_model: 'gpt-5',
          human_reviewed_at: null,
          human_reviewer_name: null,
          review_state: 'under_discussion',
          your_score: 3,
          your_decision: 'do_not_release'
        }
      ]
    },
    {
      assignment_id: 12,
      gene_id: 102,
      gene_symbol: 'GANAB',
      state: 'assigned',
      assigned_at: '2026-12-01T10:00:00Z',
      due_at: '2026-12-15T10:00:00Z',
      completed_at: null,
      associations: [
        {
          association_id: 203,
          disease_id: 'MONDO:0010916',
          disease_name: 'polycystic kidney disease 3 with or without polycystic liver disease',
          relationship_type: 'mendelian',
          evidence_strength: 'Definitive',
          approval_kind: 'ai',
          approval_model: 'gpt-5',
          human_reviewed_at: null,
          human_reviewer_name: null,
          review_state: 'in_review',
          your_score: null,
          your_decision: null
        }
      ]
    },
    {
      assignment_id: 13,
      gene_id: 103,
      gene_symbol: 'IFT140',
      state: 'assigned',
      assigned_at: '2026-12-01T10:00:00Z',
      due_at: '2026-12-15T10:00:00Z',
      completed_at: null,
      associations: [
        {
          association_id: 204,
          disease_id: 'MONDO:0004691',
          disease_name: 'autosomal dominant polycystic kidney disease',
          relationship_type: 'mendelian',
          evidence_strength: 'Definitive',
          approval_kind: 'ai',
          approval_model: 'gpt-5',
          human_reviewed_at: null,
          human_reviewer_name: null,
          review_state: null,
          your_score: null,
          your_decision: null
        }
      ]
    }
  ]
}

async function mountView(
  component: object,
  {
    path = '/reviews',
    user = makeUser('reviewer') as User | null
  }: { path?: string; user?: User | null } = {}
) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const authStore = useAuthStore()
  if (user) {
    authStore.user = user
    authStore.accessToken = 'test-token'
  }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { render: () => null } },
      { path: '/reviews', component: { render: () => null } },
      { path: '/profile', component: { render: () => null } },
      { path: '/genes', component: { render: () => null } },
      { path: '/dashboard', component: { render: () => null } },
      { path: '/network-analysis', component: { render: () => null } },
      { path: '/data-sources', component: { render: () => null } },
      { path: '/curation/guide', component: { render: () => null } },
      { path: '/curation/associations', component: { render: () => null } },
      { path: '/curation/associations/:symbol', component: { render: () => null } },
      { path: '/tutorials', component: { render: () => null } },
      { path: '/about', component: { render: () => null } }
    ]
  })
  await router.push(path)
  await router.isReady()

  wrapper = mount(
    { render: () => h(TooltipProvider, () => h(component)) },
    {
      global: {
        plugins: [router, pinia],
        stubs: { KGDBLogo: true, NotificationPrefsCard: true }
      },
      attachTo: document.body
    }
  )
  await flushPromises()
  return { wrapper, router, authStore }
}

describe('MyReviews view', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.removeItem('kgdb-reviews-onboarding-dismissed')
    resetVideos()
    mockedReviewsApi.getOpenCount.mockResolvedValue(7)
  })

  it('lists reviews from other batches, also without a current batch', async () => {
    mockedReviewsApi.getMyQueue.mockResolvedValue({
      ...SAMPLE_QUEUE,
      batch_number: null,
      rows: [],
      earlier_rows: [SAMPLE_QUEUE.rows[0]!]
    })
    const { wrapper: w } = await mountView(MyReviews)
    const earlier = w.get('[data-testid="earlier-reviews"]')
    expect(earlier.find('a[href="/curation/associations/DNAJB11"]').exists()).toBe(true)
    expect(earlier.text()).toContain('Your score: 9')
    const open = earlier.findAll('a').filter(a => a.text() === 'Open')
    expect(open.map(a => a.attributes('href'))).toEqual(['/curation/associations/DNAJB11'])
  })

  it('tells same-named associations apart, each with its own score', async () => {
    const base = SAMPLE_QUEUE.rows[0]!
    const cfh = {
      ...base,
      gene_symbol: 'CFH',
      associations: [
        { ...base.associations[0]!, disease_name: 'aHUS', your_score: 9 },
        {
          ...base.associations[1]!,
          disease_name: 'aHUS',
          relationship_type: 'susceptibility' as const,
          risk_allele: 'CFH-H3 haplotype',
          your_score: 0
        }
      ]
    }
    mockedReviewsApi.getMyQueue.mockResolvedValue({
      ...SAMPLE_QUEUE,
      rows: [cfh],
      earlier_rows: [{ ...cfh, assignment_id: 99 }]
    })
    const { wrapper: w } = await mountView(MyReviews)

    const lines = w.findAll('tbody tr')
    expect(lines).toHaveLength(2)
    expect(lines[0]!.text()).toContain('Mendelian')
    expect(lines[0]!.find('td.tabular-nums').text()).toBe('9')
    expect(lines[1]!.text()).toContain('Susceptibility · CFH-H3 haplotype')
    expect(lines[1]!.find('td.tabular-nums').text()).toBe('0')

    const card = w.get('[data-testid="queue-mobile-card"]').text()
    expect(card).toMatch(/Mendelian.*Score: 9.*Susceptibility · CFH-H3 haplotype.*Score: 0/s)

    const earlier = w.get('[data-testid="earlier-reviews"]').text()
    expect(earlier).toMatch(/Mendelian.*score: 9.*Susceptibility · CFH-H3 haplotype.*score: 0/s)
  })

  it('keeps the row of a gene without a published association', async () => {
    mockedReviewsApi.getMyQueue.mockResolvedValue({
      ...SAMPLE_QUEUE,
      rows: [{ ...SAMPLE_QUEUE.rows[1]!, associations: [] }]
    })
    const { wrapper: w } = await mountView(MyReviews)
    expect(w.get('tbody tr').text()).toContain('GANAB')
  })

  it('uses the singular for a batch of one gene', async () => {
    mockedReviewsApi.getMyQueue.mockResolvedValue({
      ...SAMPLE_QUEUE,
      total_genes: 1,
      done_genes: 0
    })
    const { wrapper: w } = await mountView(MyReviews)
    expect(w.text()).toContain('Cystic and ciliopathy · 1 gene')
    expect(w.text()).toMatch(/0 of 1\s+gene\s/)
    expect(w.text()).not.toContain('1 genes')
  })

  it('has no earlier reviews section without any', async () => {
    mockedReviewsApi.getMyQueue.mockResolvedValue(SAMPLE_QUEUE)
    const { wrapper: w } = await mountView(MyReviews)
    expect(w.find('[data-testid="earlier-reviews"]').exists()).toBe(false)
  })

  it('renders queue header, progress bar, ontology terms, AI chips, scores, and row actions', async () => {
    mockedReviewsApi.getMyQueue.mockResolvedValue(SAMPLE_QUEUE)
    const { wrapper: w } = await mountView(MyReviews)

    expect(w.find('h1').text()).toBe('My reviews')
    expect(w.text()).toContain('Batch 1 · Cystic and ciliopathy · 10 genes')
    expect(w.text()).toContain('3 of 10 genes')
    expect(w.text()).toContain('done in batch 1')
    expect(w.text()).toContain('The next batch opens when this one is done')

    const progress = w.get('[role="progressbar"]')
    expect(progress.attributes('aria-valuenow')).toBe('30')
    expect(progress.attributes('aria-valuemin')).toBe('0')
    expect(progress.attributes('aria-valuemax')).toBe('100')

    // Disease OntologyTerms and AI classification chips
    expect(w.text()).toContain('autosomal dominant polycystic kidney disease')
    expect(w.text()).toContain('MONDO:0004691')
    expect(w.text()).toContain('ciliopathy')
    expect(w.text()).toContain('MONDO:0005308')
    expect(w.text()).toContain('Definitive')
    expect(w.text()).toContain('Limited')

    // Double review is dropped everywhere
    expect(w.text()).not.toContain('Second reviewer')

    const rows = w.findAll('tbody')
    expect(rows).toHaveLength(3)

    // Mobile cards render one card per gene with clickable gene symbol and action button
    const mobileCards = w.findAll('[data-testid="queue-mobile-card"]')
    expect(mobileCards).toHaveLength(3)
    expect(mobileCards[0]!.find('a[href="/curation/associations/DNAJB11"]').text()).toBe('DNAJB11')
    expect(mobileCards[1]!.find('a[href="/curation/associations/GANAB"]').text()).toBe('GANAB')

    // Row 1 (DNAJB11): completed, clickable gene symbol, one score per association, Open link
    expect(rows[0]!.find('td:first-child a[href="/curation/associations/DNAJB11"]').text()).toBe(
      'DNAJB11'
    )
    expect(rows[0]!.findAll('td.tabular-nums').map(td => td.text())).toEqual(['9', '3'])
    const openLink = rows[0]!.find('td:last-child a[href="/curation/associations/DNAJB11"]')
    expect(openLink.text()).toBe('Open')

    // Row 2 (GANAB): first assigned, clickable gene symbol, muted "–", primary Review button (bg-primary)
    expect(rows[1]!.find('td:first-child a[href="/curation/associations/GANAB"]').text()).toBe(
      'GANAB'
    )
    expect(rows[1]!.text()).toContain('–')
    const primaryReview = rows[1]!.find('td:last-child a[href="/curation/associations/GANAB"]')
    expect(primaryReview.text()).toBe('Review')
    expect(primaryReview.classes()).toContain('bg-primary')

    // Row 3 (IFT140): second assigned, clickable gene symbol, muted "–", outline Review button (border, not bg-primary)
    expect(rows[2]!.find('td:first-child a[href="/curation/associations/IFT140"]').text()).toBe(
      'IFT140'
    )
    expect(rows[2]!.text()).toContain('–')
    const outlineReview = rows[2]!.find('td:last-child a[href="/curation/associations/IFT140"]')
    expect(outlineReview.text()).toBe('Review')
    expect(outlineReview.classes()).not.toContain('bg-primary')
    expect(outlineReview.classes()).toContain('border')

    // Footer + privacy/opt-in copy + profile consent link when display_consent is false
    const footer = w.get('[data-testid="credit-consent-footer"]')
    expect(footer.text()).toContain('Outside my expertise')
    expect(footer.text()).toContain(
      'Your scores and comments stay internal. Public attribution (name and ORCID) appears on released records only when you opt in on Profile.'
    )
    expect(footer.text()).not.toContain(
      'Your reviews appear under your name and ORCID once a record is released.'
    )
    expect(footer.find('a[href="/profile"]').text()).toContain(
      'Manage public credit consent in your profile'
    )
    expect(mockedReviewsApi.getOpenCount).toHaveBeenCalledTimes(1)
  })

  it('renders Returned to pool chip for declined rows instead of pending status', async () => {
    const declinedQueue: MyQueueResponse = {
      ...SAMPLE_QUEUE,
      rows: [
        {
          ...SAMPLE_QUEUE.rows[2]!,
          assignment_id: 99,
          gene_symbol: 'PKHD1',
          state: 'declined'
        }
      ]
    }
    mockedReviewsApi.getMyQueue.mockResolvedValue(declinedQueue)
    const { wrapper: w } = await mountView(MyReviews)

    const row = w.get('tbody tr')
    expect(row.text()).toContain('Returned to pool')
    expect(row.text()).not.toContain('AI-reviewed · pending human review')

    const mobileCard = w.get('[data-testid="queue-mobile-card"]')
    expect(mobileCard.text()).toContain('Returned to pool')
    expect(mobileCard.text()).not.toContain('AI-reviewed · pending human review')
  })

  it('shows Reviewer guide action, dismissible onboarding card, and missing-ORCID reminder', async () => {
    mockedReviewsApi.getMyQueue.mockResolvedValue(SAMPLE_QUEUE)
    const { wrapper: w } = await mountView(MyReviews, {
      user: makeUser('reviewer', { orcid: null })
    })

    // Reviewer guide button in PageHeader actions
    const header = w.get('[data-slot="page-header"]')
    expect(header.find('a[href="/curation/guide"]').text()).toContain('Reviewer guide')

    // Dismissible 3-step quick-start card
    const onboarding = w.get('[data-testid="reviews-onboarding"]')
    expect(onboarding.text()).toContain('1. Set ORCID & credit on Profile')
    expect(onboarding.text()).toContain('2. Pull a batch of 10 genes')
    expect(onboarding.text()).toContain('3. Inspect lumping/splitting & evidence, then score')
    expect(onboarding.find('a[href="/profile"]').exists()).toBe(true)
    expect(onboarding.find('a[href="/curation/guide"]').exists()).toBe(true)
    // Walkthrough link hidden when videoManifest is absent
    expect(onboarding.find('a[href="/tutorials#07-expert-review"]').exists()).toBe(false)

    // Walkthrough link appears once videoManifest is loaded
    const { manifest, status } = useVideos()
    status.value = 'ready'
    manifest.value = { version: '1.0.0', license: 'CC BY 4.0', videos: [] }
    await flushPromises()
    expect(onboarding.find('a[href="/tutorials#07-expert-review"]').exists()).toBe(true)

    // Missing ORCID reminder strip shown when orcid is absent
    const orcidReminder = w.get('[data-testid="missing-orcid-reminder"]')
    expect(orcidReminder.find('a[href="/profile"]').exists()).toBe(true)

    // Dismiss persists in localStorage
    await onboarding.get('button[aria-label="Dismiss quick start"]').trigger('click')
    expect(w.find('[data-testid="reviews-onboarding"]').exists()).toBe(false)
    expect(localStorage.getItem('kgdb-reviews-onboarding-dismissed')).toBe('true')

    // Remount stays dismissed and hides ORCID strip when user has ORCID
    w.unmount()
    const { wrapper: w2 } = await mountView(MyReviews, {
      user: makeUser('reviewer', { orcid: '0000-0002-1234-5678' })
    })
    expect(w2.find('[data-testid="reviews-onboarding"]').exists()).toBe(false)
    expect(w2.find('[data-testid="missing-orcid-reminder"]').exists()).toBe(false)
  })

  it('pulls next batch when current batch is done and shows alert on 409', async () => {
    const completedQueue: MyQueueResponse = {
      ...SAMPLE_QUEUE,
      done_genes: 10,
      open_genes: 0,
      can_pull_next: true,
      rows: [SAMPLE_QUEUE.rows[0]!]
    }
    const nextBatchQueue: MyQueueResponse = {
      ...SAMPLE_QUEUE,
      batch_number: 2,
      done_genes: 0,
      open_genes: 10,
      can_pull_next: false
    }
    mockedReviewsApi.getMyQueue
      .mockResolvedValueOnce(completedQueue)
      .mockResolvedValueOnce(nextBatchQueue)
    mockedReviewsApi.pullNextBatch.mockResolvedValueOnce({
      batch_number: 2,
      clinical_group: 'cyst_cilio',
      reviewer_id: 1,
      reviewer_name: 'E. Cornec-Le Gall',
      assigned_count: 10,
      gene_symbols: ['PKD1'],
      due_at: '2026-12-20T00:00:00Z'
    })

    const { wrapper: w } = await mountView(MyReviews, {
      user: makeUser('reviewer', { display_consent: true })
    })

    expect(w.get('[data-testid="credit-consent-footer"]').find('a[href="/profile"]').exists()).toBe(
      false
    )
    const pullBtn = w.findAll('button').find(b => b.text().includes('Pull next batch'))!
    expect(pullBtn.classes()).toContain('min-h-11')

    await pullBtn.trigger('click')
    await flushPromises()

    expect(mockedReviewsApi.pullNextBatch).toHaveBeenCalledWith('cyst_cilio')
    expect(w.text()).toContain('Batch 2 · Cystic and ciliopathy · 10 genes')

    // Now test 409 error alert when pool is empty
    mockedReviewsApi.getMyQueue.mockResolvedValueOnce({
      batch_number: null,
      clinical_group: null,
      total_genes: 0,
      done_genes: 0,
      open_genes: 0,
      can_pull_next: true,
      available_groups: ['cyst_cilio'],
      earlier_rows: [],
      rows: []
    })
    mockedReviewsApi.pullNextBatch.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: 'No unassigned genes left in this clinical group.' }
      }
    })

    w.unmount()
    const { wrapper: w2 } = await mountView(MyReviews)
    const firstBtn = w2.findAll('button').find(b => b.text().includes('Pull first batch'))!
    await firstBtn.trigger('click')
    await flushPromises()

    const alert = w2.get('[role="alert"]')
    expect(alert.text()).toContain('No unassigned genes left in this clinical group.')
  })

  it('shows DataState error with Retry on load failure', async () => {
    mockedReviewsApi.getMyQueue
      .mockRejectedValueOnce(new Error('Network error'))
      .mockResolvedValueOnce(SAMPLE_QUEUE)

    const { wrapper: w } = await mountView(MyReviews)
    const alert = w.get('[role="alert"]')
    expect(alert.text()).toContain('Could not load your review queue')

    const retryBtn = w.findAll('button').find(b => b.text().includes('Retry'))!
    await retryBtn.trigger('click')
    await flushPromises()

    expect(mockedReviewsApi.getMyQueue).toHaveBeenCalledTimes(2)
    expect(w.text()).toContain('GANAB')
  })
})

describe('AppHeader reviewer badge', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.removeItem('kgdb-reviews-onboarding-dismissed')
    resetVideos()
    mockedReviewsApi.getOpenCount.mockResolvedValue(7)
  })

  it('renders My reviews with open count for role === reviewer and marks Curated active on /curation routes', async () => {
    const { wrapper: w } = await mountView(AppHeader, {
      path: '/curation/associations/PKD1',
      user: makeUser('reviewer')
    })

    const reviewsLink = w.find('a[href="/reviews"]')
    expect(reviewsLink.exists()).toBe(true)
    expect(reviewsLink.text()).toContain('My reviews')
    expect(reviewsLink.text()).toContain('7')
    expect(mockedReviewsApi.getOpenCount).toHaveBeenCalledTimes(1)

    const curatedLink = w.find('a[href="/curation/associations"]')
    expect(curatedLink.attributes('aria-current')).toBe('page')
  })

  it.each(['admin', 'curator'] as const)(
    'renders My reviews with open count for role === %s when openCount > 0 and hides when 0',
    async role => {
      const { wrapper: withTasks } = await mountView(AppHeader, {
        path: '/curation/associations',
        user: makeUser(role)
      })
      const reviewsLink = withTasks.find('a[href="/reviews"]')
      expect(reviewsLink.exists()).toBe(true)
      expect(reviewsLink.text()).toContain('My reviews')
      expect(reviewsLink.text()).toContain('7')

      mockedReviewsApi.getOpenCount.mockResolvedValueOnce(0)
      const { wrapper: noTasks } = await mountView(AppHeader, {
        path: '/',
        user: makeUser(role)
      })
      expect(noTasks.find('a[href="/reviews"]').exists()).toBe(false)
    }
  )

  it.each<[string, User | null]>([
    ['viewer', makeUser('viewer')],
    ['anonymous', null]
  ])('hides My reviews for %s', async (_label, user) => {
    const { wrapper: w } = await mountView(AppHeader, { path: '/', user })
    expect(w.find('a[href="/reviews"]').exists()).toBe(false)
    expect(mockedReviewsApi.getOpenCount).not.toHaveBeenCalled()
  })
})

describe('Profile reviewer details and consent', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows Reviewer role, ORCID link, affiliation, and toggles public credit consent', async () => {
    const reviewer = makeUser('reviewer', { display_consent: false })
    mockedAuthApi.updateProfile.mockResolvedValueOnce({ ...reviewer, display_consent: true })

    const { wrapper: w } = await mountView(Profile, { path: '/profile', user: reviewer })

    expect(w.text()).toContain('Reviewer')
    const orcidLink = w.find('a[href="https://orcid.org/0000-0002-1234-5678"]')
    expect(orcidLink.exists()).toBe(true)
    expect(orcidLink.text()).toBe('0000-0002-1234-5678')
    expect(w.text()).toContain('CHU Brest')
    expect(w.text()).toContain('Show my name, ORCID and affiliation on released records')

    const consentSwitch = w.get('#display-consent')
    expect(consentSwitch.attributes('aria-checked')).toBe('false')
    await consentSwitch.trigger('click')
    await flushPromises()

    expect(mockedAuthApi.updateProfile).toHaveBeenCalledWith({ display_consent: true })
    expect(w.get('#display-consent').attributes('aria-checked')).toBe('true')
  })
})
