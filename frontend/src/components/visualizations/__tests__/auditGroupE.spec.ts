/**
 * Regression tests for Group E frontend audit fixes:
 * - D3 tooltip / innerHTML XSS elimination & per-instance listener cleanup
 * - Zoom/filter performance invariants & mbFormatter zero-step guard
 * - AlphaFold LRU cache eviction
 * - GeneTable single-select source, filterMeta max init, URL param reset
 * - NetworkAnalysis tab persistence & NetworkGraph ResizeObserver
 * - Admin modal reset, pagination reset, div-by-zero & timer cleanup
 * - DataSourceProgress WebSocket/polling coordination
 */

import { describe, it, expect, vi, afterEach } from 'vitest'
import { h, nextTick, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'

import useD3TooltipSrc from '@/composables/useD3Tooltip.ts?raw'
import proteinDomainSrc from '../ProteinDomainVisualization.vue?raw'
import geneStructureSrc from '../GeneStructureVisualization.vue?raw'
import barChartSrc from '../D3BarChart.vue?raw'
import donutChartSrc from '../D3DonutChart.vue?raw'
import upsetChartSrc from '../UpSetChart.vue?raw'
import networkAnalysisSrc from '@/views/NetworkAnalysis.vue?raw'

import { useD3Tooltip } from '@/composables/useD3Tooltip'
import D3DonutChart from '../D3DonutChart.vue'
import ProteinDomainVisualization from '../ProteinDomainVisualization.vue'
import GeneStructureVisualization from '../GeneStructureVisualization.vue'
import UpSetChart from '../UpSetChart.vue'
import ProteinStructure3D from '../ProteinStructure3D.vue'
import GeneTable from '@/components/GeneTable.vue'
import DataSourceProgress from '@/components/DataSourceProgress.vue'
import AdminUserManagement from '@/views/admin/AdminUserManagement.vue'
import AdminReleases from '@/views/admin/AdminReleases.vue'
import AdminLogViewer from '@/views/admin/AdminLogViewer.vue'
import AdminBackups from '@/views/admin/AdminBackups.vue'
import AdminCacheManagement from '@/views/admin/AdminCacheManagement.vue'
import { TooltipProvider } from '@/components/ui/tooltip'
import { fetchModel } from '@/utils/alphafold'

const mockState = vi.hoisted(() => ({
  getGenes: vi.fn(),
  getSourceOverlaps: vi.fn(),
  queryLogs: vi.fn(),
  getLogStatistics: vi.fn(),
  listReleases: vi.fn(),
  getCacheStats: vi.fn(),
  getCacheNamespaces: vi.fn(),
  getCacheHealth: vi.fn(),
  warmCache: vi.fn(),
  loadBackups: vi.fn(),
  loadBackupStats: vi.fn(),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  authStore: {
    user: { id: 1 },
    getAllUsers: vi.fn(),
    updateUser: vi.fn(),
    registerUser: vi.fn(),
    deleteUser: vi.fn()
  }
}))

vi.mock('@/api/genes', () => ({ geneApi: { getGenes: mockState.getGenes } }))
vi.mock('@/api/statistics', () => ({
  statisticsApi: { getSourceOverlaps: mockState.getSourceOverlaps }
}))
vi.mock('@/api/admin/logs', () => ({
  queryLogs: mockState.queryLogs,
  getLogStatistics: mockState.getLogStatistics,
  cleanupLogs: vi.fn(),
  exportLogs: vi.fn()
}))
vi.mock('@/api/admin/releases', () => ({
  listReleases: mockState.listReleases,
  createRelease: vi.fn(),
  updateRelease: vi.fn(),
  deleteRelease: vi.fn(),
  publishRelease: vi.fn(),
  downloadReleaseExport: vi.fn()
}))
vi.mock('@/api/admin/cache', () => ({
  getCacheStats: mockState.getCacheStats,
  getCacheNamespaces: mockState.getCacheNamespaces,
  getCacheHealth: mockState.getCacheHealth,
  warmCache: mockState.warmCache,
  clearAllCache: vi.fn(),
  clearNamespace: vi.fn(),
  getNamespaceDetails: vi.fn()
}))
vi.mock('@/composables/useBackupApi', () => ({
  useBackupApi: () => ({
    loading: ref(false),
    loadStats: mockState.loadBackupStats,
    loadBackups: mockState.loadBackups,
    createBackup: vi.fn(),
    restoreBackup: vi.fn(),
    downloadBackup: vi.fn(),
    deleteBackup: vi.fn(),
    cleanupOldBackups: vi.fn()
  })
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => mockState.authStore }))
vi.mock('@/api/client', () => ({
  default: { get: mockState.apiGet, post: mockState.apiPost },
  getClientAccessToken: () => 'test-jwt'
}))
vi.mock('vue-sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }
}))
vi.mock('ngl', () => {
  class FakeStage {
    signals = { hovered: { add: vi.fn() } }
    handleResize() {}
    removeAllComponents() {}
    setParameters() {}
    dispose() {}
    async loadFile() {
      return {
        structure: { eachAtom: vi.fn() },
        addRepresentation: vi.fn(() => ({})),
        removeRepresentation: vi.fn(),
        autoView: vi.fn()
      }
    }
  }
  return {
    Stage: FakeStage,
    Selection: class {},
    ColormakerRegistry: { addScheme: vi.fn(() => 'scheme-1'), removeScheme: vi.fn() }
  }
})

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
)
vi.stubGlobal(
  'matchMedia',
  vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
)

afterEach(() => {
  document.body.innerHTML = ''
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('Group E source invariants', () => {
  it('eliminates .html() / innerHTML XSS sinks and deep watchers in D3 visualizations', () => {
    expect(useD3TooltipSrc).not.toContain('.html(')
    expect(barChartSrc).not.toContain('.html(')
    expect(donutChartSrc).not.toContain('.html(')
    expect(upsetChartSrc).not.toContain('innerHTML')
    expect(proteinDomainSrc).not.toContain('deep: true')
    expect(geneStructureSrc).not.toContain('deep: true')
    expect(proteinDomainSrc).not.toContain("selectAll('.visualization-tooltip')")
    expect(geneStructureSrc).not.toContain("selectAll('.visualization-tooltip')")
    expect(networkAnalysisSrc).toContain(':unmount-on-hide="false"')
  })
})

describe('useD3Tooltip safety & isolation', () => {
  it('mounts string content as text (no HTML injection) and isolates body click namespaces', () => {
    vi.useFakeTimers()
    let tipA!: ReturnType<typeof useD3Tooltip>
    let tipB!: ReturnType<typeof useD3Tooltip>

    const w = mount(
      {
        setup() {
          tipA = useD3Tooltip()
          tipB = useD3Tooltip()
          return () => h('div')
        }
      },
      { attachTo: document.body }
    )
    const ev = { pageX: 10, pageY: 20 } as MouseEvent

    tipA.show(ev, '<img src=x onerror=alert(1)>')
    const tips = document.querySelectorAll('.visualization-tooltip')
    expect(tips).toHaveLength(1)
    expect(tips[0]!.querySelector('img')).toBeNull()
    expect(tips[0]!.textContent).toContain('<img src=x onerror=alert(1)>')

    tipA.pin(ev, 'tip A')
    tipB.pin(ev, 'tip B')
    vi.advanceTimersByTime(150)

    const pinnedTips = document.querySelectorAll<HTMLElement>('.visualization-tooltip')
    expect(pinnedTips[0]!.style.pointerEvents).toBe('auto')
    expect(pinnedTips[1]!.style.pointerEvents).toBe('auto')

    // Unpinning A must reset pointer-events: none (no invisible click blocker) and not remove B's listener
    tipA.unpin()
    expect(pinnedTips[0]!.style.pointerEvents).toBe('none')
    expect(tipB.isPinned.value).toBe(true)
    document.body.dispatchEvent(new window.MouseEvent('click', { bubbles: true }))
    expect(tipB.isPinned.value).toBe(false)
    expect(pinnedTips[1]!.style.pointerEvents).toBe('none')

    w.unmount()
    expect(document.querySelectorAll('.visualization-tooltip')).toHaveLength(0)
  })
})

describe('Visualization XSS & edge-case guards', () => {
  it('D3DonutChart shows 0.0% (never NaN%) when total is zero', () => {
    const w = mount(D3DonutChart, {
      props: {
        data: [
          { category: '<b>Definitive</b>', gene_count: 0 },
          { category: 'Limited', gene_count: 0 }
        ]
      }
    })
    const items = w.findAll('[data-testid="donut-legend"] li').map(li => li.text())
    expect(items).toEqual(['<b>Definitive</b>0 (0.0%)', 'Limited0 (0.0%)'])
    expect(w.html()).not.toContain('NaN')
    w.unmount()
  })

  it('ProteinDomainVisualization escapes tooltip payloads, validates clinvarId and uses unique clipPath IDs', async () => {
    const origWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get: () => 900
    })
    try {
      const props = {
        uniprotData: {
          accession: 'P12345',
          protein_name: 'Demo',
          length: 200,
          domains: [{ type: 'Domain', description: '<b>PF</b>', start: 10, end: 80, length: 70 }],
          pfam_refs: [{ id: 'PF0001/../../x', entry_name: 'PF' }]
        },
        clinvarData: {
          protein_variants: [
            {
              position: 50,
              protein_change: '<img src=x onerror=alert(1)>',
              category: 'pathogenic',
              effect_category: 'missense',
              classification: 'Pathogenic',
              accession: 'VCVjavascript:alert(1)'
            }
          ]
        }
      }
      const w1 = mount(ProteinDomainVisualization, { props, attachTo: document.body })
      const w2 = mount(ProteinDomainVisualization, { props, attachTo: document.body })
      await flushPromises()

      const clip1 = w1.get('clipPath').attributes('id')
      const clip2 = w2.get('clipPath').attributes('id')
      expect(clip1).not.toBe(clip2)

      // Trigger lollipop click to pin tooltip
      w1.get('.lollipop-group circle').element.dispatchEvent(
        new window.MouseEvent('click', { bubbles: true })
      )
      const tip = document.querySelector('.visualization-tooltip')!
      expect(tip.querySelector('img')).toBeNull()
      expect(tip.querySelector('a')).toBeNull() // invalid non-numeric clinvarId rejected
      expect(tip.textContent).toContain('<img src=x onerror=alert(1)>')

      w1.unmount()
      w2.unmount()
    } finally {
      if (origWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origWidth)
    }
  })

  it('GeneStructureVisualization renders safely when start === end (zero tick step)', async () => {
    const origWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get: () => 900
    })
    try {
      const w = mount(GeneStructureVisualization, {
        props: {
          geneSymbol: 'TINY',
          ensemblData: {
            chromosome: '1',
            start: 5000,
            end: 5000,
            strand: '+',
            canonical_transcript: {
              transcript_id: 'ENST1',
              exons: [{ exon_id: 'E1', start: 5000, end: 5000, length: 1 }]
            }
          }
        },
        attachTo: document.body
      })
      await flushPromises()
      expect(w.find('svg').exists()).toBe(true)
      w.unmount()
    } finally {
      if (origWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origWidth)
    }
  })

  it('UpSetChart mobile fallback builds DOM nodes with textContent (no XSS)', async () => {
    const origWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get: () => 360
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: { render: () => null } }]
    })
    await router.push('/')
    await router.isReady()

    mockState.getSourceOverlaps.mockResolvedValue({
      data: {
        sets: [{ name: '<img src=x onerror=alert(1)>', cardinality: 5 }],
        intersections: [{ sets: ['<img src=x onerror=alert(1)>'], size: 5 }],
        total_unique_genes: 5,
        overlap_statistics: { genes_in_all_sources: 5, single_source_genes: 5 }
      }
    })
    try {
      const w = mount(UpSetChart, {
        global: { plugins: [router] },
        attachTo: document.body
      })
      await flushPromises()
      const table = w.get('.upset-plot table')
      expect(table.find('img').exists()).toBe(false)
      expect(table.text()).toContain('<img src=x onerror=alert(1)>')
      w.unmount()
    } finally {
      if (origWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origWidth)
    }
  })

  it('UpSetChart ignores a slower stale loadAvailableSources response after a newer filter toggle', async () => {
    const origWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get: () => 360
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: { render: () => null } }]
    })
    await router.push('/')
    await router.isReady()

    const payload = (name: string) => ({
      data: {
        sets: [{ name, cardinality: 5 }],
        intersections: [{ sets: [name], size: 5 }],
        total_unique_genes: 5,
        overlap_statistics: { genes_in_all_sources: 5, single_source_genes: 5 }
      }
    })

    let resolveStale!: (_value: ReturnType<typeof payload>) => void
    const stalePromise = new Promise<ReturnType<typeof payload>>(r => {
      resolveStale = r
    })

    mockState.getSourceOverlaps
      .mockResolvedValueOnce(payload('InitSource')) // loadTotalGenes
      .mockResolvedValueOnce(payload('InitSource')) // initial loadAvailableSources
      .mockReturnValueOnce(stalePromise) // slow tier change
      .mockResolvedValueOnce(payload('FreshSource')) // newer toggle

    try {
      const w = mount(UpSetChart, {
        props: { selectedTiers: ['tier1'], showInsufficientEvidence: false },
        global: { plugins: [router] },
        attachTo: document.body
      })
      await flushPromises()
      expect(w.text()).toContain('InitSource')

      // Trigger slow tier change, then a newer toggle that resolves first
      await w.setProps({ selectedTiers: ['tier2'] })
      await w.setProps({ showInsufficientEvidence: true })
      await flushPromises()
      expect(w.text()).toContain('FreshSource')

      const callsBeforeStale = mockState.getSourceOverlaps.mock.calls.length
      resolveStale(payload('StaleSource'))
      await flushPromises()

      expect(w.text()).toContain('FreshSource')
      expect(w.text()).not.toContain('StaleSource')
      expect(mockState.getSourceOverlaps.mock.calls.length).toBe(callsBeforeStale)
      w.unmount()
    } finally {
      if (origWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origWidth)
    }
  })

  it('ProteinStructure3D resets virtual list scrollTop when visible variants shrink', async () => {
    const origGetContext = window.HTMLCanvasElement.prototype.getContext
    const origClientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
    window.HTMLCanvasElement.prototype.getContext = vi.fn((type: string) => {
      if (type === '2d') {
        return {
          clearRect: vi.fn(),
          fillRect: vi.fn(),
          fillStyle: '',
          getImageData: () => ({ data: new Uint8ClampedArray([10, 20, 30, 255]) })
        }
      }
      return { getExtension: () => ({ loseContext: vi.fn() }) }
    }) as never
    Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
      configurable: true,
      get: () => 300
    })
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation((async (url: string) => {
      if (url.includes('/api/prediction/')) {
        return {
          ok: true,
          status: 200,
          json: async () => [
            {
              entryId: 'AF-P99999-F1',
              uniprotAccession: 'P99999',
              latestVersion: 4,
              cifUrl: 'https://x/P99999.cif',
              uniprotStart: 1,
              uniprotEnd: 100
            }
          ]
        }
      }
      return { ok: true, status: 200, blob: async () => new Blob(['cif']) }
    }) as never)

    const variants = [
      ...Array.from({ length: 50 }, (_, i) => ({
        accession: `VCV${String(i + 1).padStart(6, '0')}`,
        position: i + 1,
        protein_change: `p.Ala${i + 1}Gly`,
        category: 'pathogenic',
        classification: 'Pathogenic',
        effect_category: 'missense'
      })),
      {
        accession: 'VCV000901',
        position: 91,
        protein_change: 'p.Ser91Thr',
        category: 'benign',
        classification: 'Benign',
        effect_category: 'missense'
      },
      {
        accession: 'VCV000902',
        position: 92,
        protein_change: 'p.Val92Ile',
        category: 'benign',
        classification: 'Benign',
        effect_category: 'missense'
      }
    ]

    try {
      const w = mount(
        () =>
          h(TooltipProvider, () =>
            h(ProteinStructure3D, {
              uniprotData: { accession: 'P99999', length: 100, protein_name: 'Demo' },
              clinvarData: { protein_variants: variants }
            })
          ),
        { attachTo: document.body }
      )
      await flushPromises()
      await nextTick()

      const scrollContainer = w.get('aside .overflow-y-auto').element as HTMLElement
      scrollContainer.scrollTo = ((opts?: { top?: number } | number, y?: number) => {
        scrollContainer.scrollTop = typeof opts === 'number' ? (y ?? 0) : (opts?.top ?? 0)
      }) as typeof scrollContainer.scrollTo
      scrollContainer.scrollTop = 1800
      scrollContainer.dispatchEvent(new Event('scroll'))
      await nextTick()

      // Before filtering, scrolled deep into the list: first benign items aren't at scrollTop 0
      expect(scrollContainer.scrollTop).toBe(1800)

      // Toggle off Pathogenic -> visible shrinks from 52 to 2 benign variants
      const pathoBtn = w
        .get('[aria-label="Classification filter"]')
        .findAll('button')
        .find(b => b.text().includes('Pathogenic'))!
      await pathoBtn.trigger('click')
      await nextTick()

      expect(scrollContainer.scrollTop).toBe(0)
      const items = w.findAll('aside ul li')
      expect(items).toHaveLength(2)
      expect(w.get('aside ul').text()).toContain('p.Ser91Thr')
      expect(w.get('aside ul').text()).toContain('p.Val92Ile')
      w.unmount()
    } finally {
      fetchMock.mockRestore()
      window.HTMLCanvasElement.prototype.getContext = origGetContext
      if (origClientHeight) {
        Object.defineProperty(HTMLElement.prototype, 'clientHeight', origClientHeight)
      }
    }
  })
})

describe('AlphaFold LRU model cache', () => {
  it('evicts the least-recently-used entry once more than 8 models are cached', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation((async (url: string) => {
      if (url.includes('/api/prediction/')) {
        const acc = url.split('/').pop()!
        return {
          ok: true,
          status: 200,
          json: async () => [
            { entryId: `AF-${acc}-F1`, uniprotAccession: acc, cifUrl: `https://x/${acc}.cif` }
          ]
        }
      }
      return { ok: true, status: 200, blob: async () => new Blob(['cif']) }
    }) as never)

    try {
      // Load 8 distinct models: LRU0..LRU7
      for (let i = 0; i < 8; i++) {
        await fetchModel(`LRU${i}`)
      }
      // Touch LRU0 so LRU1 becomes the oldest
      await fetchModel('LRU0')
      const callsBefore9th = fetchMock.mock.calls.length

      // Load 9th model -> evicts LRU1, keeps LRU0
      await fetchModel('LRU8')
      expect(fetchMock.mock.calls.length).toBe(callsBefore9th + 2)

      const callsAfter9th = fetchMock.mock.calls.length
      await fetchModel('LRU0') // still cached
      expect(fetchMock.mock.calls.length).toBe(callsAfter9th)

      await fetchModel('LRU1') // was evicted -> refetched
      expect(fetchMock.mock.calls.length).toBe(callsAfter9th + 2)
    } finally {
      fetchMock.mockRestore()
    }
  })
})

describe('GeneTable filter & URL state fixes', () => {
  it('enforces single-select sources, initializes max evidence count, and resets state on back navigation', async () => {
    mockState.getGenes.mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      perPage: 10,
      pageCount: 1,
      meta: {
        filters: {
          available_sources: ['ClinGen', 'GenCC'],
          evidence_count: { min: 1, max: 9 }
        }
      }
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/genes', component: GeneTable }]
    })
    await router.push('/genes?search=PKD1&source=ClinGen&page=2')
    await router.isReady()

    const w = mount(() => h(TooltipProvider, () => h(RouterView)), {
      global: { plugins: [router] },
      attachTo: document.body
    })
    await flushPromises()
    await new Promise(r => setTimeout(r, 120))

    // Initialized max count from filterMeta (9, not stuck at 7)
    expect(w.text()).toContain('1–9')

    // Selecting a second source replaces the first (single-select)
    const sourcesBtn = w.findAll('button').find(b => b.text().startsWith('Sources'))!
    await sourcesBtn.trigger('click')
    await flushPromises()
    document.getElementById('source-GenCC')!.click()
    await flushPromises()
    expect(mockState.getGenes).toHaveBeenLastCalledWith(
      expect.objectContaining({ source: 'GenCC', page: 1 })
    )
    expect(document.getElementById('source-ClinGen')!.getAttribute('aria-checked')).toBe('false')
    expect(document.getElementById('source-GenCC')!.getAttribute('aria-checked')).toBe('true')

    // Navigating back to bare /genes resets search, source, and page to defaults
    await new Promise(r => setTimeout(r, 120))
    await router.push('/genes')
    await flushPromises()
    expect(mockState.getGenes).toHaveBeenLastCalledWith(
      expect.objectContaining({ search: '', source: null, page: 1 })
    )
    w.unmount()
  })

  it('preserves min_count query bound when filterMeta updates max evidence count', async () => {
    mockState.getGenes.mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      perPage: 10,
      pageCount: 1,
      meta: {
        filters: {
          available_sources: ['ClinGen', 'GenCC'],
          evidence_count: { min: 1, max: 9 }
        }
      }
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/genes', component: GeneTable }]
    })
    await router.push('/genes?min_count=3')
    await router.isReady()

    const w = mount(() => h(TooltipProvider, () => h(RouterView)), {
      global: { plugins: [router] },
      attachTo: document.body
    })
    await flushPromises()

    expect(mockState.getGenes).toHaveBeenCalledWith(expect.objectContaining({ minCount: 3 }))
    expect(w.text()).toContain('3–9')
    expect(w.text()).not.toContain('1–9')
    w.unmount()
  })
})

describe('Admin modal, pagination & cache fixes', () => {
  it('AdminUserManagement resets edit state when closed via update:open(false)', async () => {
    mockState.authStore.getAllUsers.mockResolvedValue([
      {
        id: 2,
        username: 'alice',
        email: 'alice@example.org',
        full_name: 'Alice',
        role: 'curator',
        is_active: true,
        is_verified: true
      }
    ])
    const w = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()

    ;(document.querySelector('table button[aria-label="Edit alice"]') as HTMLElement).click()
    await flushPromises()
    expect(document.body.textContent).toContain('Edit User')

    // Close dialog via Escape key (triggers update:open(false))
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()

    const addBtn = w.findAll('button').find(b => b.text().includes('Add User'))!
    await addBtn.trigger('click')
    await flushPromises()
    expect(document.body.textContent).toContain('Create New User')
    expect((document.getElementById('username') as { value: string }).value).toBe('')
    w.unmount()
  })

  it('AdminReleases resets edit state on close and Add opens clean Create form', async () => {
    mockState.listReleases.mockResolvedValue({
      data: {
        data: [
          {
            id: 5,
            version: '2026.10',
            status: 'draft',
            release_notes: 'Draft notes',
            created_at: '2026-10-01T00:00:00Z'
          }
        ]
      }
    })
    const w = mount(() => h(TooltipProvider, () => h(AdminReleases)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()

    ;(document.querySelector('button[aria-label="Edit 2026.10"]') as HTMLElement).click()
    await flushPromises()
    expect(document.body.textContent).toContain('Edit Release')

    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()

    const createBtn = w.findAll('button').find(b => b.text().includes('Create Release'))!
    await createBtn.trigger('click')
    await flushPromises()
    expect(document.body.textContent).toContain('Create New Release')
    w.unmount()
  })

  it('AdminLogViewer resets currentPage to 1 on Apply Filters and Enter', async () => {
    mockState.getLogStatistics.mockResolvedValue({ data: {} })
    mockState.queryLogs.mockResolvedValue({
      data: { logs: [], pagination: { total: 100 } }
    })
    const w = mount(() => h(TooltipProvider, () => h(AdminLogViewer)), {
      global: { stubs: { AdminHeader: true } }
    })
    await flushPromises()

    // Go to page 2
    await w.get('button[aria-label="Next page"]').trigger('click')
    await flushPromises()
    expect(mockState.queryLogs).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 25 }))

    // Click Apply Filters -> offset resets to 0
    const applyBtn = w.findAll('button').find(b => b.text().includes('Apply Filters'))!
    await applyBtn.trigger('click')
    await flushPromises()
    expect(mockState.queryLogs).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 0 }))
    w.unmount()
  })

  it('AdminBackups removes dead Time Range filter and resets page on Apply & Clear', async () => {
    mockState.loadBackupStats.mockResolvedValue({
      total_backups: 60,
      latest_backup_date: null,
      total_size_gb: 1,
      retention_days: 30
    })
    mockState.loadBackups.mockResolvedValue({ backups: [], total: 60 })
    const w = mount(() => h(TooltipProvider, () => h(AdminBackups)), {
      global: { stubs: { AdminHeader: true } }
    })
    await flushPromises()

    expect(w.text()).not.toContain('Time Range')

    await w.get('button[aria-label="Next page"]').trigger('click')
    await flushPromises()
    expect(mockState.loadBackups).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 25 }))

    const applyBtn = w.findAll('button').find(b => b.text().includes('Apply Filters'))!
    await applyBtn.trigger('click')
    await flushPromises()
    expect(mockState.loadBackups).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 0 }))

    await w.get('button[aria-label="Next page"]').trigger('click')
    await flushPromises()
    const clearBtn = w.findAll('button').find(b => b.text().trim() === 'Clear')!
    await clearBtn.trigger('click')
    await flushPromises()
    expect(mockState.loadBackups).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 0 }))
    w.unmount()
  })

  it('AdminCacheManagement guards zero hit_rate division and clears warmTimeout on unmount', async () => {
    vi.useFakeTimers()
    mockState.getCacheStats
      .mockResolvedValueOnce({ data: { hit_rate: 0, total_entries: 0 } })
      .mockResolvedValueOnce({ data: { hit_rate: 0.5, total_entries: 10 } })
    mockState.getCacheNamespaces.mockResolvedValue({ data: [] })
    mockState.getCacheHealth.mockResolvedValue({ data: { status: 'healthy' } })
    mockState.warmCache.mockResolvedValue({})

    const w = mount(() => h(TooltipProvider, () => h(AdminCacheManagement)), {
      global: { stubs: { AdminHeader: true } }
    })
    await flushPromises()

    // Refresh triggers hit_rate transition 0 -> 0.5: must not display Infinity/NaN
    const refreshBtn = w.findAll('button').find(b => b.text().includes('Refresh Stats'))!
    await refreshBtn.trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('Infinity')
    expect(w.text()).not.toContain('NaN')

    // Trigger warmCache, unmount before 2000ms timer fires -> no extra loadStats call
    const callsBeforeWarm = mockState.getCacheStats.mock.calls.length
    const warmBtn = w.findAll('button').find(b => b.text().includes('Warm Cache'))!
    await warmBtn.trigger('click')
    await flushPromises()
    w.unmount()

    await vi.advanceTimersByTimeAsync(5000)
    expect(mockState.getCacheStats.mock.calls.length).toBe(callsBeforeWarm)
  })
})

describe('DataSourceProgress polling/WebSocket coordination', () => {
  it('stops polling while WebSocket is open, auto-expands on running WS message, and resumes on close', async () => {
    vi.useFakeTimers()
    const sockets: FakeWs[] = []
    class FakeWs {
      static CONNECTING = 0
      static OPEN = 1
      static CLOSING = 2
      static CLOSED = 3
      readyState = FakeWs.CONNECTING
      onopen: (() => void) | null = null
      onclose: (() => void) | null = null
      onmessage: ((_e: { data: string }) => void) | null = null
      onerror: (() => void) | null = null
      constructor() {
        sockets.push(this)
      }
      send() {}
      close() {
        this.readyState = FakeWs.CLOSED
      }
    }
    vi.stubGlobal('WebSocket', FakeWs)
    mockState.apiGet.mockResolvedValue({ data: { data: [] } })

    const w = mount(DataSourceProgress, { attachTo: document.body })
    await flushPromises()
    expect(mockState.apiGet).toHaveBeenCalledTimes(1)

    // Open WebSocket -> stops 3s polling
    sockets[0]!.readyState = FakeWs.OPEN
    sockets[0]!.onopen?.()
    await vi.advanceTimersByTimeAsync(9000)
    expect(mockState.apiGet).toHaveBeenCalledTimes(1)

    // WS message with running source auto-expands
    sockets[0]!.onmessage?.({
      data: JSON.stringify({
        type: 'initial_status',
        data: [{ source_name: 'PubTator', status: 'running', category: 'data_source' }]
      })
    })
    await nextTick()
    expect(w.text()).toContain('Live')

    // WS closes -> polling resumes every 3s
    sockets[0]!.readyState = FakeWs.CLOSED
    sockets[0]!.onclose?.()
    await vi.advanceTimersByTimeAsync(3100)
    expect(mockState.apiGet).toHaveBeenCalledTimes(2)

    w.unmount()
  })
})
