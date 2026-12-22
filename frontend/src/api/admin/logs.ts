/**
 * System Logs API endpoints
 * Admin module: most functions return Promise<AxiosResponse<T>> (callers use .data)
 * Exception: exportLogs collects several pages into one result
 */

import apiClient from '@/api/client'
import type { AxiosResponse } from 'axios'

/** Parameters for log queries */
export interface LogQueryParams {
  level?: string
  source?: string
  request_id?: string
  /** Case-insensitive text to find in the message */
  search?: string
  start_time?: string
  end_time?: string
  limit?: number
  offset?: number
  sort_by?: string
  sort_order?: string
}

/** One page of logs; rows are shown and exported as the backend sends them */
export interface LogPage {
  logs: Record<string, unknown>[]
  pagination: { total: number; limit: number; offset: number; has_more: boolean }
}

/** Largest page the backend serves */
const EXPORT_PAGE_SIZE = 1000
/** Most rows one export collects, newest first by default */
export const EXPORT_MAX_ROWS = 10000

/**
 * Query logs with filters
 */
export const queryLogs = (params: LogQueryParams = {}): Promise<AxiosResponse<LogPage>> => {
  const queryParams = new URLSearchParams()

  if (params.level) queryParams.append('level', params.level)
  if (params.source) queryParams.append('source', params.source)
  if (params.request_id) queryParams.append('request_id', params.request_id)
  if (params.search) queryParams.append('search', params.search)
  if (params.start_time) queryParams.append('start_time', params.start_time)
  if (params.end_time) queryParams.append('end_time', params.end_time)
  if (params.limit) queryParams.append('limit', String(params.limit))
  if (params.offset) queryParams.append('offset', String(params.offset))
  if (params.sort_by) queryParams.append('sort_by', params.sort_by)
  if (params.sort_order) queryParams.append('sort_order', params.sort_order)

  return apiClient.get(`/api/admin/logs/?${queryParams.toString()}`)
}

/**
 * Get log statistics
 */
export const getLogStatistics = (hours = 24): Promise<AxiosResponse<unknown>> =>
  apiClient.get(`/api/admin/logs/statistics?hours=${hours}`)

/**
 * Clean up old logs
 */
export const cleanupLogs = (days = 30): Promise<AxiosResponse<unknown>> =>
  apiClient.delete(`/api/admin/logs/cleanup?days=${days}`)

/**
 * Collect every log that matches the filters, page by page from the first, up to
 * EXPORT_MAX_ROWS. `pagination.has_more` tells whether the cap left rows out.
 */
export const exportLogs = async (params: LogQueryParams = {}): Promise<LogPage> => {
  // A fixed end keeps the pages aligned while new logs arrive
  const query = { ...params, end_time: params.end_time ?? new Date().toISOString() }
  const logs: LogPage['logs'] = []
  let total: number
  let more: boolean
  do {
    const { data } = await queryLogs({ ...query, limit: EXPORT_PAGE_SIZE, offset: logs.length })
    total = data.pagination.total
    logs.push(...data.logs)
    more = data.logs.length === EXPORT_PAGE_SIZE && logs.length < total
  } while (more && logs.length < EXPORT_MAX_ROWS)
  return {
    logs,
    pagination: { total, limit: logs.length, offset: 0, has_more: more }
  }
}

export default {
  queryLogs,
  getLogStatistics,
  cleanupLogs,
  exportLogs
}
