import { describe, it, expect, vi, beforeEach } from 'vitest'
import { h } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createHead } from '@unhead/vue/client'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.mock('@/api/curation', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/curation')>()),
  curationApi: { listPublished: vi.fn() }
}))

vi.mock('@/api/genes', () => ({
  geneApi: {
    getGene: vi
      .fn()
      .mockResolvedValue({ evidence_score: 87.34, evidence_tier: 'comprehensive_support' })
  }
}))

vi.mock('@/api/reviews', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/reviews')>()),
  reviewsApi: {
    getGeneContext: vi.fn(),
    submitReview: vi.fn(),
    getOpenCount: vi.fn().mockResolvedValue(0)
  }
}))

import { curationApi, type Association } from '@/api/curation'
import { reviewsApi } from '@/api/reviews'
import ReviewPanel from '@/components/curation/ReviewPanel.vue'
import { TooltipProvider } from '@/components/ui/tooltip'
import { useAuthStore } from '@/stores/auth'
import CuratedGene from '@/views/CuratedGene.vue'

const api = vi.mocked(curationApi)
const mockReviewsApi = vi.mocked(reviewsApi)
const RECORD = {
  id: 1,
  gene_id: 1,
  gene_symbol: 'CLDN10',
  disease_id: 'MONDO:0060564',
  disease_name: 'HELIX syndrome',
  relationship_type: 'mendelian',
  evidence_strength: 'Definitive',
  moi: 'HP:0000007',
  citations: ['PMID:28686597'],
  evidence_summary: 'Biallelic loss of function causes HELIX syndrome.',
  status: 'published',
  curator_id: 1,
  reviewer_id: 2,
  created_at: '2026-10-31T00:00:00Z',
  updated_at: '2026-10-31T00:00:00Z',
  submitted_at: null,
  reviewed_at: null,
  published_at: '2026-10-31T00:00:00Z'
} as Association

const mountFor = async (
  symbol: string,
  role?: 'reviewer' | 'admin' | 'curator',
  accessToken: string | null = 'test-token'
) => {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:rest(.*)', component: { render: () => null } }]
  })
  const pinia = createPinia()
  if (role) {
    const auth = useAuthStore(pinia)
    auth.accessToken = accessToken
    auth.user = {
      id: 9,
      username: 'expert',
      email: 'expert@example.org',
      full_name: 'E. Cornec-Le Gall',
      role,
      is_active: true,
      is_verified: true,
      permissions: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z'
    }
  }
  const wrapper = mount(
    { render: () => h(TooltipProvider, () => h(CuratedGene, { symbol })) },
    {
      global: { plugins: [router, pinia, createHead()] }
    }
  )
  await flushPromises()
  return wrapper
}

describe('CuratedGene', () => {
  beforeEach(() => vi.clearAllMocks())

  it("shows only that gene's published associations, linking to the gene page", async () => {
    api.listPublished.mockResolvedValue({
      data: [RECORD],
      meta: { total: 1, limit: 100, offset: 0 }
    })
    const w = await mountFor('CLDN10')
    expect(api.listPublished).toHaveBeenCalledWith({ gene_symbol: 'CLDN10' })
    expect(w.find('h1').text()).toBe('CLDN10')
    expect(w.text()).toContain('HELIX syndrome')
    expect(w.text()).toContain('Biallelic loss of function')
    expect(w.find('a[href="/genes/CLDN10"]').exists()).toBe(true)
    expect(w.find('a[href="/curation/associations"]').text()).toBe('Curated Associations') // breadcrumb only
    // No visible card title under the page header, only a hidden h2 for the outline (#539)
    const h2 = w.findAll('h2')
    expect(h2).toHaveLength(1)
    expect(h2[0]!.classes()).toContain('sr-only')
    const score = w.find('[data-testid="kgdb-score"]').text()
    expect(score).toContain('87.3')
    expect(score).toContain('not changed by these curations')
    expect(w.find('a[href="/about#scoring"]').exists()).toBe(true)
    expect(w.find('a[href="/about#curation"]').exists()).toBe(true)
  })

  it('offers Share and Export for the gene', async () => {
    api.listPublished.mockResolvedValue({
      data: [RECORD],
      meta: { total: 1, limit: 100, offset: 0 }
    })
    const w = await mountFor('CLDN10')
    expect(w.find('button[aria-label="Share — copy link to this page"]').exists()).toBe(true)
    const exp = w.find('button[aria-label="Export curated associations"]')
    expect(exp.exists()).toBe(true)
    expect(exp.attributes('disabled')).toBeUndefined()
  })

  it('says so when the gene has no published association', async () => {
    api.listPublished.mockResolvedValue({ data: [], meta: { total: 0, limit: 100, offset: 0 } })
    const w = await mountFor('PKD1')
    expect(w.text()).toContain('No published expert-reviewed associations for PKD1.')
  })

  it('does not call getGeneContext for public visitors', async () => {
    api.listPublished.mockResolvedValue({
      data: [RECORD],
      meta: { total: 1, limit: 100, offset: 0 }
    })
    const w = await mountFor('CLDN10')
    expect(mockReviewsApi.getGeneContext).not.toHaveBeenCalled()
    expect(w.find('aside[aria-label="Your review"]').exists()).toBe(false)
  })

  it('shows ReviewPanel, batch header, and My reviews breadcrumb for an assigned reviewer', async () => {
    api.listPublished.mockResolvedValue({
      data: [{ ...RECORD, approval_kind: 'ai', review_state: 'in_review' }],
      meta: { total: 1, limit: 100, offset: 0 }
    })
    mockReviewsApi.getGeneContext.mockResolvedValue({
      assigned: true,
      assignment_id: 12,
      batch_number: 1,
      batch_position: 4,
      batch_total: 10,
      clinical_group: 'cyst_cilio',
      assignment_state: 'assigned',
      reviews_by_association: {},
      next_gene_symbol: 'GANAB'
    })

    const w = await mountFor('CLDN10', 'reviewer')
    expect(mockReviewsApi.getGeneContext).toHaveBeenCalledWith('CLDN10')
    expect(w.find('aside[aria-label="Your review"]').exists()).toBe(true)
    expect(w.getComponent(ReviewPanel).props('nextGeneSymbol')).toBe('GANAB')
    expect(w.text()).toContain('Gene 4 of 10 in your batch · 1 association to review')
    expect(w.find('a[href="/reviews"]').text()).toBe('My reviews')
    expect(w.text()).toContain('Back to my reviews')
    expect(w.find('a[href="/curation/guide"]').text()).toContain('Reviewer guide')

    // Uses standard max-w-7xl container aligned with navbar
    expect(w.html()).toContain('max-w-7xl')
    expect(w.html()).not.toContain('max-w-[90rem]')

    // Review-mode section jump nav, mobile review jump link, and #internal-discussion wrapper
    const jumpNav = w.get('nav[aria-label="Jump to review section"]')
    expect(jumpNav.find('a[href="#gda-1"]').text()).toBe('Synopsis')
    // No evidence_data -> Lumping & splitting jump link is hidden so it is never a dead link
    expect(jumpNav.find('a[href^="#lumping-splitting"]').exists()).toBe(false)
    expect(jumpNav.find('a[href="#evidence-rows-1"]').text()).toBe('Evidence rows')
    expect(jumpNav.find('a[href="#internal-discussion"]').text()).toBe('Internal discussion')
    const mobileReviewLink = jumpNav.get('a[href="#review-panel"]')
    expect(mobileReviewLink.text()).toBe('Your review')
    expect(mobileReviewLink.classes()).toContain('lg:hidden')
    expect(w.find('#review-panel').exists()).toBe(true)
    expect(w.find('#internal-discussion').exists()).toBe(true)
  })

  it('hides the discussion while only the stored user is known, not a session', async () => {
    api.listPublished.mockResolvedValue({
      data: [RECORD],
      meta: { total: 1, limit: 100, offset: 0 }
    })
    const w = await mountFor('CLDN10', 'curator', null)
    expect(w.text()).toContain('HELIX syndrome')
    expect(w.find('#internal-discussion').exists()).toBe(false)
    useAuthStore().accessToken = 'test-token'
    await flushPromises()
    expect(w.find('#internal-discussion').exists()).toBe(true)
  })

  it('syncs sorted association order across GeneCuratedAssociations and ReviewPanel with scoped jump links', async () => {
    const weaker = {
      ...RECORD,
      id: 20,
      disease_id: 'MONDO:0000002',
      disease_name: 'Zebra nephropathy',
      relationship_type: 'susceptibility',
      evidence_strength: 'Likely association',
      approval_kind: 'ai',
      review_state: 'in_review',
      evidence_data: null
    } as Association
    const stronger = {
      ...RECORD,
      id: 10,
      disease_id: 'MONDO:0000001',
      disease_name: 'Alpha tubulopathy',
      relationship_type: 'mendelian',
      evidence_strength: 'Definitive',
      approval_kind: 'ai',
      review_state: 'in_review',
      evidence_data: {
        lumping_splitting: { applicable: true, decision: 'lump', rationale: 'Single spectrum.' },
        genetic: { probands: [{ proband_label: 'P1', points: 2 }] }
      }
    } as Association

    // API returns weaker susceptibility record first; view must sort Mendelian/Definitive first everywhere
    api.listPublished.mockResolvedValue({
      data: [weaker, stronger],
      meta: { total: 2, limit: 100, offset: 0 }
    })
    mockReviewsApi.getGeneContext.mockResolvedValue({
      assigned: true,
      assignment_id: 15,
      batch_number: 1,
      batch_position: 1,
      batch_total: 10,
      clinical_group: 'tubulopathy',
      assignment_state: 'assigned',
      reviews_by_association: {},
      next_gene_symbol: null
    })

    const w = await mountFor('CLDN10', 'reviewer')
    const panel = w.getComponent(ReviewPanel)
    expect((panel.props('associations') as Association[]).map(a => a.id)).toEqual([10, 20])
    expect((panel.props('association') as Association).id).toBe(10)

    // Scoped jump links point to active association #10, including Lumping & splitting since evidence_data is present
    const jumpNav = w.get('nav[aria-label="Jump to review section"]')
    expect(jumpNav.find('a[href="#gda-10"]').exists()).toBe(true)
    expect(jumpNav.find('a[href="#lumping-splitting-10"]').text()).toBe('Lumping & splitting')
    expect(jumpNav.find('a[href="#evidence-rows-10"]').exists()).toBe(true)
    expect(w.find('#lumping-splitting-10').exists()).toBe(true)
    expect(w.find('#evidence-rows-10').exists()).toBe(true)
    expect(w.get('#gda-10').text()).toContain('Reviewing now')
    expect(w.get('#gda-20').text()).not.toContain('Reviewing now')

    // Selecting the second association updates active highlight and hides Lumping & splitting (no evidence_data)
    panel.vm.$emit('select-association', 20)
    await flushPromises()
    expect(jumpNav.find('a[href="#gda-20"]').exists()).toBe(true)
    expect(jumpNav.find('a[href^="#lumping-splitting"]').exists()).toBe(false)
    expect(jumpNav.find('a[href="#evidence-rows-20"]').exists()).toBe(true)
    expect(w.get('#gda-20').text()).toContain('Reviewing now')
    expect(w.get('#gda-10').text()).not.toContain('Reviewing now')
  })
})
