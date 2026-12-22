/** The log export collects every matching row, not only the page on screen. */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import apiClient from '@/api/client'
import { EXPORT_MAX_ROWS, exportLogs, queryLogs } from '@/api/admin/logs'

let total = 0
const requests: URLSearchParams[] = []

beforeEach(() => {
  requests.length = 0
  vi.spyOn(apiClient, 'get').mockImplementation(async url => {
    const params = new URLSearchParams(url.split('?')[1])
    requests.push(params)
    const offset = Number(params.get('offset') ?? 0)
    const limit = Number(params.get('limit'))
    const logs = Array.from({ length: Math.max(0, Math.min(limit, total - offset)) }, (_, i) => ({
      id: offset + i
    }))
    return { data: { logs, pagination: { total, limit, offset, has_more: false } } }
  })
})

describe('log export', () => {
  it('pages from the first row within the backend limit and keeps the filters', async () => {
    total = 2300
    const result = await exportLogs({ level: 'ERROR', search: 'timeout', limit: 25, offset: 50 })

    expect(result.logs.map(l => l.id)).toEqual(Array.from({ length: 2300 }, (_, i) => i))
    expect(result.pagination).toMatchObject({ total: 2300, offset: 0, has_more: false })
    expect(requests.map(r => [r.get('offset'), r.get('limit')])).toEqual([
      [null, '1000'],
      ['1000', '1000'],
      ['2000', '1000']
    ])
    expect(requests.every(r => r.get('level') === 'ERROR' && r.get('search') === 'timeout')).toBe(
      true
    )
    // One fixed end, so new logs do not shift the pages
    expect(new Set(requests.map(r => r.get('end_time'))).size).toBe(1)
    expect(requests[0]!.get('end_time')).toBeTruthy()
  })

  it('stops at the cap and says that rows were left out', async () => {
    total = EXPORT_MAX_ROWS + 1
    const result = await exportLogs()
    expect(result.logs).toHaveLength(EXPORT_MAX_ROWS)
    expect(result.pagination).toMatchObject({ total: EXPORT_MAX_ROWS + 1, has_more: true })
  })

  it('sends one request when nothing matches', async () => {
    total = 0
    expect((await exportLogs()).logs).toEqual([])
    expect(requests).toHaveLength(1)
  })
})

it('sends the search text', async () => {
  await queryLogs({ search: '50% & more' })
  expect(requests[0]!.get('search')).toBe('50% & more')
})
