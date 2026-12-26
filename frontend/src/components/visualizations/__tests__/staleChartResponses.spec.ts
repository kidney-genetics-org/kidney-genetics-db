/** An older request that fails late must not replace the chart a newer request already loaded. */
import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

vi.mock('vue-router', () => import('@/test/routerStub'))
const api = vi.hoisted(() => ({
  getSourceDistributions: vi.fn(),
  getEvidenceComposition: vi.fn()
}))
vi.mock('@/api/statistics', () => ({ statisticsApi: api }))
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    disconnect() {}
  }
)
vi.stubGlobal('logService', { info: vi.fn(), error: vi.fn(), warn: vi.fn() })

import EvidenceCompositionChart from '../EvidenceCompositionChart.vue'
import SourceDistributionsChart from '../SourceDistributionsChart.vue'

const distributions = {
  ClinGen: {
    metadata: { total_genes: 3, visualization_type: 'classification_donut' },
    distribution: [{ category: 'Definitive', gene_count: 3 }]
  }
}
const composition = {
  evidence_tier_distribution: [{ tier: 'comprehensive_support', tier_label: 'C', gene_count: 3 }]
}

describe.each([
  [
    'SourceDistributionsChart',
    SourceDistributionsChart,
    api.getSourceDistributions,
    distributions,
    'dl'
  ],
  [
    'EvidenceCompositionChart',
    EvidenceCompositionChart,
    api.getEvidenceComposition,
    composition,
    '[data-testid="donut-legend"]'
  ]
])('%s', (_name, chart, request, data, loaded) => {
  it('ignores a superseded request that fails late', async () => {
    let failFirst!: (_e: Error) => void
    request.mockReturnValueOnce(new Promise((_resolve, reject) => (failFirst = reject)))
    request.mockResolvedValueOnce({ data })
    const wrapper = mount(chart as object, { props: { showInsufficientEvidence: false } })
    await wrapper.setProps({ showInsufficientEvidence: true })
    await flushPromises()
    expect(wrapper.find(loaded).exists()).toBe(true)

    failFirst(new Error('timeout of 30000ms exceeded'))
    await flushPromises()
    expect(wrapper.text()).not.toContain('timeout')
    expect(wrapper.find(loaded).exists()).toBe(true)
  })
})
