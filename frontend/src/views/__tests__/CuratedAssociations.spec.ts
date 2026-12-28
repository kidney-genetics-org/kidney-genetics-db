import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, RouterView } from 'vue-router'
import { createHead } from '@unhead/vue/client'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.mock('@/api/curation', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/curation')>()),
  curationApi: {
    listPublished: vi.fn(),
    listWorkflow: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    transition: vi.fn()
  }
}))

vi.mock('@/api/reviews', async importOriginal => ({
  ...(await importOriginal<typeof import('@/api/reviews')>()),
  reviewsApi: {
    getMyQueue: vi.fn(),
    getOpenCount: vi.fn()
  }
}))

import { curationApi, type Association } from '@/api/curation'
import { reviewsApi } from '@/api/reviews'
import { useAuthStore } from '@/stores/auth'
import CuratedAssociations from '@/views/CuratedAssociations.vue'

const api = vi.mocked(curationApi)
const revApi = vi.mocked(reviewsApi)
const has = (o: object) => expect.objectContaining(o)
const base = {
  gene_id: 1,
  gene_symbol: 'PKD1',
  disease_name: 'ADPKD',
  evidence_strength: 'Definitive',
  citations: ['PMID:1'],
  evidence_summary: null,
  reviewer_id: null,
  created_at: '2026-10-26T00:00:00Z',
  updated_at: '2026-10-26T00:00:00Z',
  submitted_at: null,
  reviewed_at: null,
  published_at: null
} as const
const RECORDS: Association[] = [
  { ...base, id: 1, disease_id: 'MONDO:0000001', status: 'draft', curator_id: 10 },
  { ...base, id: 2, disease_id: 'MONDO:0000002', status: 'in_review', curator_id: 10 },
  { ...base, id: 3, disease_id: 'MONDO:0000003', status: 'in_review', curator_id: 20 },
  { ...base, id: 4, disease_id: 'OMIM:173900', status: 'published', curator_id: 20 }
]
const page = (data: Association[]) => ({
  data,
  meta: { total: data.length, limit: 100, offset: 0 }
})

async function mountAs(
  role: 'admin' | 'reviewer' | 'curator' | 'public' | null,
  url = '/curation/associations'
) {
  const pinia = createPinia()
  setActivePinia(pinia)
  if (role) {
    const auth = useAuthStore()
    auth.user = { id: 10, username: 'me', email: 'm@x', role } as never
    auth.accessToken = 'token'
  }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:rest(.*)', component: { render: () => null } }]
  })
  await router.push(url)
  const wrapper = mount(CuratedAssociations, { global: { plugins: [router, pinia, createHead()] } })
  await flushPromises()
  return Object.assign(wrapper, { router })
}

const labels = (w: Awaited<ReturnType<typeof mountAs>>, id: number) =>
  w
    .find(`[data-testid="wf-${id}"] [data-testid="wf-actions"]`)
    .findAll('button')
    .map(b => b.text())

describe('CuratedAssociations', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listPublished.mockResolvedValue(page([RECORDS[3]!]))
    api.listWorkflow.mockResolvedValue(page(RECORDS))
    revApi.getMyQueue.mockResolvedValue({
      batch_number: null,
      clinical_group: null,
      total_genes: 0,
      done_genes: 0,
      open_genes: 0,
      can_pull_next: false,
      available_groups: [],
      rows: []
    })
  })

  it('shows anonymous visitors published records with outbound links and no form', async () => {
    const w = await mountAs(null)
    expect(api.listWorkflow).not.toHaveBeenCalled()
    expect(w.find('form #gda-disease_id').exists()).toBe(false)
    const row = w.find('[data-testid="gda-row"]')
    // The row counts the citations; the PMID links are in the details row
    expect(row.text()).toContain('1 PubMed citation')
    await row
      .findAll('button')
      .find(b => b.text().includes('Details'))!
      .trigger('click')
    const hrefs = w.findAll('a').map(a => a.attributes('href'))
    expect(hrefs).toContain('https://omim.org/entry/173900')
    expect(hrefs).toContain('https://pubmed.ncbi.nlm.nih.gov/1/')
  })

  it('fetches only the workflow list when the session resolves after mount', async () => {
    const w = await mountAs(null)
    const auth = useAuthStore()
    auth.user = { id: 10, username: 'me', email: 'm@x', role: 'curator' } as never
    auth.accessToken = 'token'
    await flushPromises()
    expect(api.listPublished).toHaveBeenCalledTimes(1)
    expect(api.listWorkflow).toHaveBeenCalledTimes(2) // the page and the pending-review count
    expect(w.text()).toContain('Curation workflow')
  })

  it('shows points and AI assistance on the row, not only behind Details', async () => {
    api.listPublished.mockResolvedValue(
      page([
        {
          ...RECORDS[3]!,
          scores: { genetic: 10, experimental: 6, total: 16 },
          external_curator: 'Alice Smith',
          ai_agents: ['model-x']
        }
      ])
    )
    const row = (await mountAs(null)).find('[data-testid="gda-row"]')
    expect(row.text()).toContain('16 points')
    expect(row.text()).toContain('AI-assisted curation')
  })

  it('gates workflow buttons by authorship and status', async () => {
    const w = await mountAs('curator')
    expect(labels(w, 1)).toEqual(['Edit', 'Submit for review'])
    expect(labels(w, 2)).toEqual([]) // own record awaiting someone else's review
    expect(w.find('[data-testid="wf-2"]').text()).toContain('Awaiting review by another curator')
    expect(w.find('[data-testid="wf-3"]').text()).not.toContain('Awaiting review')
    expect(labels(w, 3)).toEqual(['Publish', 'Return to draft'])
    expect(labels(w, 4)).toEqual(['Return to draft'])
  })

  it('lets any curator take over an unedited Gene Curator import (#448)', async () => {
    const imported = { ...RECORDS[0]!, id: 5, curator_id: 99, imported_unclaimed: true }
    const claimed = { ...imported, id: 6, disease_id: 'MONDO:0000006', imported_unclaimed: false }
    api.listWorkflow.mockResolvedValue(page([imported, claimed]))
    const w = await mountAs('curator')
    expect(labels(w, 5)).toEqual(['Edit', 'Submit for review'])
    expect(labels(w, 6)).toEqual([])
    const gc = { source: 'gene_curator' } as const
    api.listWorkflow.mockResolvedValue(
      page([
        { ...imported, ...gc },
        { ...claimed, ...gc }
      ])
    )
    const w2 = await mountAs('curator')
    expect(w2.find('[data-testid="wf-5"]').text()).toContain('Gene Curator import, unclaimed')
    expect(w2.find('[data-testid="wf-6"]').text()).not.toContain('unclaimed')
  })

  it('says a search matched nothing rather than that nothing is published', async () => {
    api.listPublished.mockResolvedValue(page([]))
    const w = await mountAs(null)
    expect(w.text()).toContain('No published associations yet.')
    await w.find('#gda-filter').setValue('PKD1')
    await w.find('#gda-filter').element.form!.dispatchEvent(new Event('submit'))
    await flushPromises()
    expect(api.listPublished).toHaveBeenLastCalledWith(has({ q: 'PKD1', limit: 25, offset: 0 }))
    expect(w.text()).toContain('No published associations match “PKD1”.')
    expect(w.router.currentRoute.value.query).toEqual({ q: 'PKD1' })
  })

  it('renders a record without citations without an empty citation list', async () => {
    api.listPublished.mockResolvedValue(page([{ ...RECORDS[3]!, citations: [] }]))
    const w = await mountAs(null)
    const row = w.find('[data-testid="gda-row"]')
    expect(row.exists()).toBe(true)
    expect(row.find('[data-slot="ontology-term-list"]').exists()).toBe(false)
    expect(row.text()).not.toContain('adopted from ClinGen')
  })

  it('says an adopted ClinGen record without PMIDs points to ClinGen', async () => {
    const adopted = {
      ...RECORDS[3]!,
      citations: [],
      methodology: 'ClinGen gene-disease validity (adopted)',
      adopted_clingen: { id: 'CGGV:a' }
    }
    api.listPublished.mockResolvedValue(page([adopted as unknown as Association]))
    const w = await mountAs(null)
    expect(w.find('[data-testid="gda-row"]').text()).toContain(
      'Classification adopted from ClinGen'
    )
  })

  it('cites ClinGen beside our own curation and marks a different class', async () => {
    const ours = {
      ...RECORDS[3]!,
      relationship_type: 'mendelian',
      evidence_strength: 'Strong',
      methodology: 'KGDB Gene-Disease Validity',
      adopted_clingen: { id: 'CGGV:a', classification: 'Definitive' }
    }
    api.listPublished.mockResolvedValue(page([ours as unknown as Association]))
    const text = (await mountAs(null)).find('[data-testid="gda-row"]').text()
    expect(text).toContain('ClinGen: Definitive (differs)')
    expect(text).not.toContain('adopted from ClinGen')
  })

  it('publishes through the store', async () => {
    api.transition.mockResolvedValue(RECORDS[2]!)
    const w = await mountAs('curator')
    await w.find('[data-testid="wf-3"] [data-testid="wf-actions"] button').trigger('click')
    await flushPromises()
    expect(api.transition).toHaveBeenCalledWith(RECORDS[2], 'publish')
  })

  it('shows the reviewer the evidence they approve (#376)', async () => {
    const reviewed = { ...RECORDS[2]!, evidence_summary: 'Three families', citations: ['PMID:7'] }
    api.listWorkflow.mockResolvedValue(page([reviewed]))
    const w = await mountAs('curator')
    const row = w.find('[data-testid="wf-3"]')
    expect(row.text()).toContain('Definitive')
    expect(row.text()).toContain('Three families')
    await row
      .findAll('button')
      .find(b => b.text().includes('Details'))!
      .trigger('click')
    const details = w.find('[data-testid="wf-3-details"]')
    expect(details.find('a[href*="pubmed"]').attributes('href')).toBe(
      'https://pubmed.ncbi.nlm.nih.gov/7/'
    )
  })

  it('reloads the current version and keeps the error when a decision is refused', async () => {
    api.transition.mockRejectedValue({
      response: {
        status: 409,
        data: { error: { detail: 'the record changed since you loaded it' } }
      }
    })
    const w = await mountAs('curator')
    api.listWorkflow.mockClear()
    await w.find('[data-testid="wf-3"] [data-testid="wf-actions"] button').trigger('click')
    await flushPromises()
    expect(api.listWorkflow).toHaveBeenCalled()
    expect(w.find('[role="alert"]').text()).toContain('changed since you loaded it')
  })

  it('lists susceptibility records in their own table, not as a Mendelian class', async () => {
    const risk = {
      ...RECORDS[3]!,
      id: 5,
      disease_id: 'MONDO:0000005',
      relationship_type: 'susceptibility',
      evidence_strength: 'Likely association'
    } as Association
    api.listPublished.mockResolvedValue(page([RECORDS[3]!, risk]))
    const w = await mountAs(null)
    const mendelian = w.find('[data-testid="published-mendelian"]')
    const susceptibility = w.find('[data-testid="published-susceptibility"]')
    expect(mendelian.text()).toContain('OMIM:173900')
    expect(mendelian.text()).not.toContain('Likely association')
    expect(susceptibility.text()).toContain('Likely association')
  })

  it('shows one class chip per susceptibility row, with or without a risk allele', async () => {
    const risk = (id: number, risk_allele: string | null) =>
      ({
        ...RECORDS[3]!,
        id,
        disease_id: 'MONDO:0013860',
        relationship_type: 'susceptibility',
        evidence_strength: 'Likely association',
        risk_allele
      }) as Association
    api.listPublished.mockResolvedValue(page([risk(5, null), risk(6, 'rs17831251 C')]))
    const rows = (await mountAs(null)).findAll('[data-testid="gda-row"]')
    expect(rows.map(r => r.text().split('Likely association').length - 1)).toEqual([1, 1])
    expect(rows[1]!.text()).toContain('rs17831251 C')
  })

  it('marks Gene Curator imports in the workflow and shows their provenance', async () => {
    const imported = {
      ...RECORDS[2]!,
      source: 'gene_curator',
      external_id: 'GC-7',
      external_url: 'https://example.org/c/7',
      moi: 'HP:0000006',
      moi_label: 'Autosomal dominant inheritance'
    } as Association
    api.listWorkflow.mockResolvedValue(page([imported]))
    const w = await mountAs('curator')
    const row = w.find('[data-testid="wf-3"]')
    expect(row.text()).toContain('Gene Curator import')
    expect(row.find('[data-testid="moi"]').text()).toContain('AD')
    expect(row.find('[data-testid="moi"]').text()).toContain('Autosomal dominant inheritance')
    // Provenance sits behind the row's Details toggle
    const toggle = row.findAll('button').find(b => b.text().includes('Details'))!
    expect(toggle.attributes('aria-expanded')).toBe('false')
    await toggle.trigger('click')
    const details = w.find('[data-testid="wf-3-details"]')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(details.find('a[href="https://example.org/c/7"]').exists()).toBe(true)
  })

  it('lets long evidence and disease cells wrap instead of widening the table', async () => {
    // TableCell defaults to whitespace-nowrap; long diagnostics pushed Actions off-screen
    const w = await mountAs('curator')
    const cells = w.find('[data-testid="wf-3"]').findAll('td')
    // MOI, Classification, Evidence, Status, Actions (gene and disease are in the pair header)
    expect(cells[2]!.classes()).toContain('whitespace-normal')
    expect(cells[4]!.classes()).not.toContain('whitespace-nowrap')
  })

  it('groups records of one gene-disease pair under one header with MOI per row', async () => {
    const pair = (id: number, moi: string, label: string) =>
      ({
        ...RECORDS[3]!,
        id,
        disease_id: 'MONDO:0004691',
        disease_name: 'autosomal dominant polycystic kidney disease',
        moi,
        moi_label: label
      }) as Association
    api.listPublished.mockResolvedValue(
      page([
        pair(11, 'HP:0000006', 'Autosomal dominant inheritance'),
        pair(12, 'HP:0000007', 'Autosomal recessive inheritance')
      ])
    )
    const w = await mountAs(null)
    const table = w.find('[data-testid="published-mendelian"]')
    const headers = table.findAll('[data-testid="gda-pair"]')
    expect(headers).toHaveLength(1)
    expect(headers[0]!.text()).toContain('PKD1')
    expect(headers[0]!.text()).toContain('autosomal dominant polycystic kidney disease')
    const rows = table.findAll('[data-testid="gda-row"]')
    expect(rows.map(r => r.find('[data-testid="moi"] [aria-hidden="true"]').text())).toEqual([
      'AD',
      'AR'
    ])
    expect(headers[0]!.text()).toContain('2 associations')
  })

  it("links a pair to all of its gene's associations when the gene has more (#539)", async () => {
    const casr = (id: number, disease_id: string, gene_association_count: number) =>
      ({
        ...RECORDS[3]!,
        id,
        gene_symbol: 'CASR',
        disease_id,
        gene_association_count
      }) as Association
    api.listPublished.mockResolvedValue(
      page([casr(21, 'MONDO:0011013', 3), casr(22, 'MONDO:0007791', 3)])
    )
    const links = (await mountAs(null)).findAll('[data-testid="gda-gene-count"]')
    expect(links.map(l => l.text())).toEqual(['All 3 CASR associations', 'All 3 CASR associations'])
    expect(links[0]!.attributes('href')).toBe('/curation/associations/CASR')
    // A gene whose only association is this pair gets no link
    api.listPublished.mockResolvedValue(page([casr(23, 'MONDO:0011013', 1)]))
    expect((await mountAs(null)).find('[data-testid="gda-gene-count"]').exists()).toBe(false)
  })

  it('links a risk allele shared with another gene (#539)', async () => {
    const shared = {
      ...RECORDS[3]!,
      id: 31,
      gene_symbol: 'CFHR3',
      relationship_type: 'susceptibility',
      evidence_strength: 'Uncertain association',
      risk_allele: 'CFHR3-CFHR1 deletion',
      shared_risk_allele_genes: ['CFHR1']
    } as Association
    api.listPublished.mockResolvedValue(page([shared]))
    const row = (await mountAs(null)).find('[data-testid="gda-row"]')
    expect(row.text()).toContain('shared with CFHR1')
    expect(row.find('a[href="/curation/associations/CFHR1"]').exists()).toBe(true)
  })

  it('pages on the server and keeps search, page and size in the URL', async () => {
    api.listPublished.mockResolvedValue({
      data: [RECORDS[3]!],
      meta: { total: 120, limit: 50, offset: 50 }
    })
    const w = await mountAs(null, '/curation/associations?q=pkd&page=2&size=50')
    expect(api.listPublished).toHaveBeenCalledWith(has({ q: 'pkd', limit: 50, offset: 50 }))
    expect((w.find('#gda-filter').element as { value: string }).value).toBe('pkd')
    expect(w.text()).toContain('120 associations')
    expect(w.text()).toContain('Page 2 of 3')
    await w.find('[aria-label="Go to next page"]').trigger('click')
    await flushPromises()
    expect(api.listPublished).toHaveBeenLastCalledWith(has({ q: 'pkd', limit: 50, offset: 100 }))
    expect(w.router.currentRoute.value.query).toEqual({ q: 'pkd', page: '3', size: '50' })
  })

  it('restores sort and classification filters from the URL and clears them', async () => {
    const w = await mountAs(
      null,
      '/curation/associations?q=col4&sort_by=classification&sort_order=desc&strength=Definitive&strength=Strong&strength=Bogus'
    )
    expect(api.listPublished).toHaveBeenCalledWith({
      q: 'col4',
      evidence_strength: ['Definitive', 'Strong'],
      sort_by: 'classification',
      sort_order: 'desc',
      limit: 25,
      offset: 0
    })
    expect(w.find('[aria-label="Sort by"]').text()).toContain('Strongest classification')
    const clear = w.find('[aria-label="Clear all filters"]')
    expect(clear.attributes('disabled')).toBeUndefined()
    await clear.trigger('click')
    await flushPromises()
    expect(api.listPublished).toHaveBeenLastCalledWith(
      has({ q: undefined, evidence_strength: undefined, sort_by: 'gene', sort_order: 'asc' })
    )
    expect(w.router.currentRoute.value.query).toEqual({})
    expect(w.find('[aria-label="Clear all filters"]').attributes('disabled')).toBeDefined()
  })

  it('ignores an unknown sort key in the URL', async () => {
    await mountAs(null, '/curation/associations?sort_by=password&sort_order=desc')
    expect(api.listPublished).toHaveBeenCalledWith(has({ sort_by: 'gene', sort_order: 'desc' }))
  })

  it('puts the pager above the table and makes classification and date sortable', async () => {
    const w = await mountAs(null)
    const card = w.find('[data-testid="published-mendelian"]').element.parentElement!
    expect(card.firstElementChild!.textContent).toContain('Rows per page')
    const headers = w.find('[data-testid="published-mendelian"] thead').findAll('button')
    expect(headers.map(b => b.text())).toEqual(['Classification', 'Published'])
  })

  it('falls back to the first page for a malformed page or size in the URL', async () => {
    await mountAs(null, '/curation/associations?page=-4&size=7')
    expect(api.listPublished).toHaveBeenCalledWith(has({ q: undefined, limit: 25, offset: 0 }))
  })

  it('marks AI-approved imports and lets a curator mark them human-reviewed (#639)', async () => {
    const ai = {
      ...RECORDS[3]!,
      id: 5,
      disease_id: 'MONDO:0000005',
      source: 'gene_curator',
      approval_kind: 'ai',
      approval_model: 'model-x'
    } as Association
    const reviewed = { ...ai, id: 6, disease_id: 'MONDO:0000006', human_reviewed_at: '2026-10-31' }
    api.listPublished.mockResolvedValue(page([ai, reviewed, RECORDS[3]!]))
    api.listWorkflow.mockImplementation(async p => page(p?.pending_human ? [ai] : [...RECORDS, ai]))
    api.transition.mockResolvedValue(ai)
    const w = await mountAs('curator')
    const rows = w.findAll('[data-testid="gda-row"]').map(r => r.text())
    expect(rows.filter(t => t.includes('AI-reviewed · pending human review'))).toHaveLength(1)
    expect(rows.filter(t => t.includes('Human-reviewed'))).toHaveLength(1)
    expect(labels(w, 5)).toEqual(['Mark human-reviewed', 'Return to draft'])
    expect(labels(w, 4)).toEqual(['Return to draft'])

    const filter = w.find('[data-testid="wf-pending-human"]')
    expect(filter.text()).toBe('Pending human review (1)')
    await filter.trigger('click')
    await flushPromises()
    expect(api.listWorkflow).toHaveBeenCalledWith(
      expect.objectContaining({ pending_human: true, offset: 0 })
    )
    expect(filter.attributes('aria-pressed')).toBe('true')
    expect(w.find('[data-testid="wf-4"]').exists()).toBe(false)
    await w.find('[data-testid="wf-5"] [data-testid="wf-actions"] button').trigger('click')
    await flushPromises()
    expect(api.transition).toHaveBeenCalledWith(ai, 'human-review')
  })

  it('shows assigned review chips and inline row badges for admins and reviewers, never anonymous users', async () => {
    revApi.getMyQueue.mockResolvedValueOnce({
      batch_number: 1,
      clinical_group: 'neoplasia',
      total_genes: 2,
      done_genes: 0,
      open_genes: 2,
      can_pull_next: false,
      available_groups: ['neoplasia'],
      rows: [
        {
          assignment_id: 1,
          gene_id: 1,
          gene_symbol: 'PKD1',
          state: 'assigned',
          assigned_at: '2026-12-05T00:00:00Z',
          due_at: '2026-12-26T00:00:00Z',
          completed_at: null,
          associations: []
        },
        {
          assignment_id: 2,
          gene_id: 2,
          gene_symbol: 'WT1',
          state: 'assigned',
          assigned_at: '2026-12-05T00:00:00Z',
          due_at: '2026-12-26T00:00:00Z',
          completed_at: null,
          associations: []
        }
      ]
    })

    const w = await mountAs('admin')
    const strip = w.find('[data-testid="assigned-review-strip"]')
    expect(strip.exists()).toBe(true)
    expect(strip.text()).toContain('2 genes open')
    expect(strip.text()).toContain('Batch 1')
    expect(strip.find('a[href="/reviews"]').exists()).toBe(true)

    const chips = strip.findAll('[data-testid="assigned-gene-chip"]')
    expect(chips.map(c => c.text())).toEqual(['PKD1', 'WT1'])
    expect(chips[0]!.attributes('href')).toBe('/curation/associations/PKD1')

    // Published PKD1 row gets the inline "Assigned to you" badge
    const rowBadge = w.find('[data-testid="gda-assigned-chip"]')
    expect(rowBadge.exists()).toBe(true)
    expect(rowBadge.text()).toContain('Assigned to you')
    expect(rowBadge.attributes('href')).toBe('/curation/associations/PKD1')

    // Anonymous visitors never see the strip or row badge
    revApi.getMyQueue.mockClear()
    const anon = await mountAs(null)
    expect(anon.find('[data-testid="assigned-review-strip"]').exists()).toBe(false)
    expect(anon.find('[data-testid="gda-assigned-chip"]').exists()).toBe(false)
    expect(revApi.getMyQueue).not.toHaveBeenCalled()
  })

  it('does not claim that nothing is published when the list could not be loaded', async () => {
    api.listPublished.mockRejectedValue({ response: { status: 500 } })
    const w = await mountAs('curator')
    expect(w.text()).toContain('Request failed')
    expect(w.text()).toContain('could not be loaded')
    expect(w.text()).not.toContain('No published associations')
    // The next request clears the shared error, but the published list is still unknown
    await w.get('[data-testid="wf-pending-human"]').trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('No published associations')
  })

  it('sets a canonical URL and a description', async () => {
    await mountAs(null)
    await vi.waitFor(() => {
      const canonical = document.head.querySelector('link[rel="canonical"]')
      expect(canonical?.getAttribute('href')).toMatch(/\/curation\/associations$/)
      const description = document.head.querySelector('meta[name="description"]')
      expect(description?.getAttribute('content')).toContain('gene–disease associations')
    })
  })
})

describe('CuratedAssociations URL', () => {
  const LIST = '/curation/associations'
  /** The view inside a real RouterView; /slow is a lazy route the test releases itself */
  async function mountRouted(url: string) {
    const pinia = createPinia()
    setActivePinia(pinia)
    let release!: () => void
    const chunk = new Promise<{ render: () => null }>(resolve => {
      release = () => resolve({ render: () => null })
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: LIST, component: CuratedAssociations },
        { path: '/slow', component: () => chunk },
        { path: '/:rest(.*)', component: { render: () => null } }
      ]
    })
    await router.push(url)
    const replace = vi.spyOn(router, 'replace')
    const w = mount(RouterView, { global: { plugins: [router, pinia, createHead()] } })
    await flushPromises()
    const at = () => router.currentRoute.value.fullPath
    return { w, router, replace, release, at }
  }
  const nextPage = '[aria-label="Go to next page"]'

  beforeEach(() => {
    vi.clearAllMocks()
    api.listPublished.mockResolvedValue({
      data: [RECORDS[3]!],
      meta: { total: 120, limit: 25, offset: 0 }
    })
  })

  it('updates the URL before the list answers and leaves it alone otherwise', async () => {
    const { w, replace, at } = await mountRouted(`${LIST}?q=pkd&page=2`)
    expect(replace).not.toHaveBeenCalled()
    api.listPublished.mockReturnValue(new Promise(() => {}))
    await w.get(nextPage).trigger('click')
    await flushPromises()
    expect(at()).toBe(`${LIST}?q=pkd&page=3`)
    expect(replace).toHaveBeenCalledTimes(1)
  })

  it('does not cancel a navigation that starts while the list loads', async () => {
    let answer!: () => void
    api.listPublished.mockReturnValue(
      new Promise(resolve => (answer = () => resolve(page([RECORDS[3]!]))))
    )
    const { router, release, at } = await mountRouted(LIST)
    const navigation = router.push('/slow')
    await flushPromises()
    answer()
    await flushPromises()
    release()
    await navigation
    expect(at()).toBe('/slow')
  })

  it("does not write a late search or page onto the next page's URL", async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const { w, router, release, at } = await mountRouted(LIST)
      await w.get('#gda-filter').setValue('COL4A5')
      const navigation = router.push('/slow')
      await vi.advanceTimersByTimeAsync(400) // the debounced search fires while /slow loads
      release()
      await navigation
      await vi.advanceTimersByTimeAsync(400)
      expect(at()).toBe('/slow')
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps searching after a cancelled navigation', async () => {
    const { w, router, at } = await mountRouted(LIST)
    const stop = router.beforeEach(() => false)
    await router.push('/genes')
    stop()
    await w.get(nextPage).trigger('click')
    await flushPromises()
    expect(at()).toBe(`${LIST}?page=2`)
  })

  it('keeps searching after a link to this list replaced a slow navigation', async () => {
    const { w, router, at } = await mountRouted(`${LIST}?q=pkd`)
    void router.push('/slow') // its page never loads
    await flushPromises()
    await router.push(LIST)
    await flushPromises()
    await w.get(nextPage).trigger('click')
    await flushPromises()
    expect(at()).toBe(`${LIST}?page=2`)
  })

  it('follows back, forward and links to the same page', async () => {
    const { w, router, at } = await mountRouted(`${LIST}?q=pkd`)
    await router.push(LIST)
    await flushPromises()
    expect(api.listPublished).toHaveBeenLastCalledWith(has({ q: undefined }))
    router.back()
    await vi.waitFor(() => expect(at()).toBe(`${LIST}?q=pkd`))
    await flushPromises()
    expect(api.listPublished).toHaveBeenLastCalledWith(has({ q: 'pkd' }))
    expect((w.get('#gda-filter').element as { value: string }).value).toBe('pkd')
    expect(api.listPublished).toHaveBeenCalledTimes(3)

    await router.push('/genes')
    expect(api.listPublished).toHaveBeenCalledTimes(3)
    router.back()
    await vi.waitFor(() => expect(api.listPublished).toHaveBeenCalledTimes(4))
    expect(at()).toBe(`${LIST}?q=pkd`)
  })

  it('writes the last page into the URL when the requested one no longer exists', async () => {
    api.listPublished
      .mockResolvedValueOnce({ data: [], meta: { total: 30, limit: 25, offset: 200 } })
      .mockResolvedValue({ data: [RECORDS[3]!], meta: { total: 30, limit: 25, offset: 25 } })
    const { at } = await mountRouted(`${LIST}?page=9`)
    expect(at()).toBe(`${LIST}?page=2`)
  })
})
