/**
 * Request columns appear only when a row on the page has request data (#423); filters and
 * exports describe the moment they are requested.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { h } from 'vue'
import { TooltipProvider } from '@/components/ui/tooltip'
import AdminLogViewer from '@/views/admin/AdminLogViewer.vue'
import { exportLogs, queryLogs } from '@/api/admin/logs'
import { toast } from 'vue-sonner'

const log = (id: number, extra = {}) => ({
  id,
  timestamp: '2026-10-27T10:00:00Z',
  level: 'INFO',
  message: `message ${id}`,
  ...extra
})

vi.mock('@/api/admin/logs', () => ({
  queryLogs: vi.fn(),
  getLogStatistics: vi.fn(async () => ({ data: {} })),
  cleanupLogs: vi.fn(),
  exportLogs: vi.fn()
}))
vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() } }))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
)

beforeEach(() => vi.clearAllMocks())

async function headers(logs: object[]) {
  vi.mocked(queryLogs).mockResolvedValue({
    data: { logs, pagination: { total: logs.length } }
  } as never)
  const w = mount(() => h(TooltipProvider, () => h(AdminLogViewer)), {
    global: { stubs: { AdminHeader: true } }
  })
  await flushPromises()
  const names = w.findAll('thead th').map(th => th.text())
  w.unmount()
  return names
}

describe('AdminLogViewer request columns', () => {
  it('hides Method, Path, Status and Duration when no row has them', async () => {
    expect(await headers([log(1), log(2)])).toEqual(['Timestamp', 'Level', 'Message', 'Actions'])
  })

  it('shows them when any row is a request log', async () => {
    const names = await headers([
      log(1),
      log(2, { method: 'GET', path: '/api/genes', status_code: 200, duration_ms: 12 })
    ])
    expect(names).toEqual([
      'Timestamp',
      'Level',
      'Method',
      'Path',
      'Status',
      'Duration',
      'Message',
      'Actions'
    ])
  })
})

describe('AdminLogViewer filters and export', () => {
  const page = (logs: object[]) => ({ data: { logs, pagination: { total: logs.length } } }) as never
  const mountViewer = async () => {
    const w = mount(() => h(TooltipProvider, () => h(AdminLogViewer)), {
      global: { stubs: { AdminHeader: true } }
    })
    await flushPromises()
    return w
  }
  const click = async (w: Awaited<ReturnType<typeof mountViewer>>, text: string) => {
    await w
      .findAll('button')
      .find(b => b.text().includes(text))!
      .trigger('click')
    await flushPromises()
  }

  it('ends the time range at the moment the filters are applied', async () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-10-27T10:00:00Z') })
    try {
      vi.mocked(queryLogs).mockResolvedValue(page([]))
      const w = await mountViewer()
      vi.setSystemTime(new Date('2026-10-27T10:30:00Z'))
      await click(w, 'Apply Filters')
      expect(queryLogs).toHaveBeenLastCalledWith(
        expect.objectContaining({ end_time: '2026-10-27T10:30:00.000Z' })
      )
      w.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps the end of the time range while paging, and moves it on a new search', async () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-10-27T10:00:00Z') })
    try {
      vi.mocked(queryLogs).mockResolvedValue({
        data: { logs: [log(1)], pagination: { total: 60 } }
      } as never)
      const w = await mountViewer()
      const lastQuery = () => vi.mocked(queryLogs).mock.lastCall![0]
      const range = { start_time: lastQuery()!.start_time, end_time: '2026-10-27T10:00:00.000Z' }
      vi.setSystemTime(new Date('2026-10-27T10:05:00Z'))
      const next = w
        .findAll('button')
        .find(b => b.find('svg.lucide-chevron-right').exists() && !b.attributes('role'))!
      await next.trigger('click')
      await flushPromises()
      expect(lastQuery()).toMatchObject({ offset: 25, ...range })

      await click(w, 'Apply Filters')
      expect(lastQuery()).toMatchObject({ offset: 0, end_time: '2026-10-27T10:05:00.000Z' })
      w.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows all logs of a request, whatever was filtered before', async () => {
    vi.mocked(queryLogs).mockResolvedValue(page([log(1, { request_id: 'req-1' })]))
    const w = await mountViewer()
    await w.get('input[placeholder^="Search"]').setValue('timeout')
    await click(w, 'Frontend Errors')
    vi.mocked(queryLogs).mockClear()
    await w.get('[aria-label="Show all logs of this request"]').trigger('click')
    await flushPromises()
    expect(queryLogs).toHaveBeenCalledTimes(1)
    const query = vi.mocked(queryLogs).mock.lastCall![0]
    expect(query).toMatchObject({ request_id: 'req-1', offset: 0 })
    for (const other of ['search', 'source', 'level', 'start_time']) {
      expect(query).not.toHaveProperty(other)
    }
    w.unmount()
  })

  it('keeps the newer rows when an older request answers late', async () => {
    let answerFirst!: (_r: never) => void
    vi.mocked(queryLogs).mockReturnValueOnce(new Promise(resolve => (answerFirst = resolve)))
    vi.mocked(queryLogs).mockResolvedValue(page([log(2)]))
    const w = await mountViewer()
    await w.get('input[placeholder^="Search"]').setValue(' second ')
    await w.get('input[placeholder^="Search"]').trigger('keyup.enter')
    await flushPromises()
    expect(queryLogs).toHaveBeenLastCalledWith(expect.objectContaining({ search: 'second' }))

    answerFirst(page([log(1)]))
    await flushPromises()
    expect(w.find('tbody').text()).toContain('message 2')
    expect(w.find('tbody').text()).not.toContain('message 1')
    w.unmount()
  })

  it('exports with the filters and warns when the export is incomplete', async () => {
    vi.mocked(queryLogs).mockResolvedValue(page([log(1)]))
    vi.mocked(exportLogs).mockResolvedValue({
      logs: [log(1)],
      pagination: { total: 12000, limit: 1, offset: 0, has_more: true }
    })
    Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} })
    const w = await mountViewer()
    await w.get('input[placeholder^="Search"]').setValue('timeout')
    await click(w, 'Export')
    expect(exportLogs).toHaveBeenCalledWith(expect.objectContaining({ search: 'timeout' }))
    expect(vi.mocked(toast.warning).mock.calls[0]![0]).toContain('12,000')
    expect(toast.success).not.toHaveBeenCalled()
    w.unmount()
  })

  it('says why an export failed', async () => {
    vi.mocked(queryLogs).mockResolvedValue(page([]))
    vi.mocked(exportLogs).mockRejectedValue({
      response: { data: { error: { detail: 'Search text is too long' } } }
    })
    const w = await mountViewer()
    await click(w, 'Export')
    expect(vi.mocked(toast.error).mock.calls[0]![0]).toContain('Search text is too long')
    w.unmount()
  })
})
