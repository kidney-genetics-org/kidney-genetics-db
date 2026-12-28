import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'

vi.mock('@/api/curationReports', () => ({
  curationReportsApi: { list: vi.fn(), setStatus: vi.fn() }
}))

import {
  curationReportsApi,
  type Report,
  type ReportList,
  type ReportStatus
} from '@/api/curationReports'
import CurationReports from '@/views/CurationReports.vue'
import * as csvUtils from '@/utils/csv'

const mockList = vi.mocked(curationReportsApi.list)
const result = (status: ReportStatus): ReportList => ({
  data: [
    {
      id: 1,
      gene_symbol: 'PKD1',
      association_id: null,
      kind: 'problem',
      message: `A ${status} report`,
      reporter_name: null,
      reporter_email: null,
      status,
      handled_by: null,
      handled_at: null,
      created_at: '2026-10-01T00:00:00Z'
    } satisfies Report
  ],
  meta: { total: 1, limit: 50, offset: 0, open_count: 0 }
})

describe('CurationReports', () => {
  beforeEach(() => vi.clearAllMocks())

  it.each(['answers', 'fails'])('ignores a slower earlier filter that %s', async outcome => {
    mockList.mockResolvedValueOnce(result('open'))
    const w = mount(CurationReports, { global: { stubs: { RouterLink: RouterLinkStub } } })
    await flushPromises()
    expect(w.text()).toContain('A open report')

    let settle!: () => void
    mockList.mockReturnValueOnce(
      new Promise((resolve, reject) => {
        settle = () => (outcome === 'answers' ? resolve(result('resolved')) : reject(new Error()))
      })
    )
    mockList.mockResolvedValueOnce(result('dismissed'))
    const filter = (label: string) => w.findAll('button').find(b => b.text() === label)!
    await filter('Resolved').trigger('click')
    await filter('Dismissed').trigger('click')
    await flushPromises()
    settle()
    await flushPromises()

    expect(mockList).toHaveBeenLastCalledWith({ status: 'dismissed' })
    expect(w.text()).toContain('A dismissed report')
    expect(w.text()).not.toContain('A resolved report')
    expect(w.find('[data-state="error"]').exists()).toBe(false)
  })

  it('exports visible reports as CSV (#559)', async () => {
    const dl = vi.spyOn(csvUtils, 'downloadFile').mockImplementation(() => {})
    mockList.mockResolvedValueOnce(result('open'))
    try {
      const w = mount(CurationReports, { global: { stubs: { RouterLink: RouterLinkStub } } })
      await flushPromises()
      await w.get('button[aria-label="Export reports as CSV"]').trigger('click')
      expect(dl).toHaveBeenCalledWith(
        expect.stringContaining('PKD1,problem,A open report,Anonymous,,2026-10-01,open'),
        expect.stringMatching(/^curation-reports-open-\d{4}-\d{2}-\d{2}\.csv$/),
        'text/csv;charset=utf-8'
      )
    } finally {
      dl.mockRestore()
    }
  })
})
