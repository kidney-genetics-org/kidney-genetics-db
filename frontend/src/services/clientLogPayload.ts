/**
 * Payload of POST /api/client-logs. Limits mirror backend/app/schemas/client_log.py: an entry
 * that exceeds one is rejected, and reports are fire-and-forget, so it would be lost silently.
 */

import type { LogEntry } from '@/types/log'

const MAX_MESSAGE = 2000
const MAX_ERROR_TYPE = 200
const MAX_STACK = 10_000
const MAX_URL = 2000
const MAX_USER_AGENT = 500
const MAX_CONTEXT_BYTES = 16_384
const CONTEXT_PREVIEW_LENGTH = 2000

export interface ClientLogPayload {
  level: string
  message: string
  error_type?: string
  error_message?: string
  stack_trace?: string
  url?: string
  user_agent?: string
  context?: Record<string, unknown>
}

type Fields = Record<string, unknown>

const isObject = (value: unknown): value is Fields =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

/** At most `max` characters, never ending in half a surrogate pair */
const clip = (value: string, max: number) =>
  value.length <= max ? value : value.slice(0, max).replace(/[\uD800-\uDBFF]$/, '')

/** First non-empty string, clipped */
function pick(max: number, ...candidates: unknown[]): string | undefined {
  const found = candidates.find(c => typeof c === 'string' && c !== '') as string | undefined
  return found === undefined ? undefined : clip(found, max)
}

/** Upper bound of the size the backend measures: ASCII-escaped JSON with ", " and ": " */
const contextBytes = (json: string) =>
  json.replace(/[^\x20-\x7e]/g, '\\uFFFF').length + (json.match(/[,:]/g)?.length ?? 0)

function buildContext(data: unknown): Fields | undefined {
  if (data === null || data === undefined) return undefined
  const context = isObject(data) ? data : { value: data }
  let json: string
  try {
    json = JSON.stringify(context, (_, value) =>
      typeof value === 'bigint' ? String(value) : value
    )
  } catch {
    return { unserializable: true } // e.g. circular; the error fields are still reported
  }
  // Parsed again, so that sending cannot fail on a value handled above
  if (contextBytes(json) <= MAX_CONTEXT_BYTES) return JSON.parse(json) as Fields
  return { truncated: true, preview: clip(json, CONTEXT_PREVIEW_LENGTH) }
}

/**
 * Build the report for a sanitized log entry. Call sites log an Error itself, an object that
 * holds one ({ error }, { reason }), or loose fields ({ error: 'text', stack }).
 */
export function buildClientLogPayload(entry: LogEntry): ClientLogPayload {
  const data = isObject(entry.data) ? entry.data : {}
  // A sanitized Error is { name, message, stack }; in any other object `name` is "[REDACTED_…]"
  const error = [data, data.error, data.reason].find(
    (value): value is Fields => isObject(value) && typeof value.message === 'string'
  )
  const errorName = String(error?.name ?? '').startsWith('[') ? undefined : error?.name
  return {
    level: entry.level,
    message: clip(entry.message, MAX_MESSAGE),
    error_type: pick(MAX_ERROR_TYPE, data.error_type, errorName),
    error_message: pick(
      MAX_MESSAGE,
      data.error_message,
      error?.message,
      data.error,
      data.reason,
      entry.data
    ),
    stack_trace: pick(MAX_STACK, error?.stack, data.stack),
    url: pick(MAX_URL, entry.url),
    user_agent: pick(MAX_USER_AGENT, entry.userAgent),
    context: buildContext(entry.data)
  }
}
