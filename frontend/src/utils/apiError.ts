/** Response bodies the API can return for a failed request. */
interface ApiErrorBody {
  error?: { detail?: unknown; message?: unknown } | string // a string from the rate limiter
  detail?: unknown
}

const text = (value: unknown): string | undefined =>
  typeof value === 'string' && value.trim() ? value.trim() : undefined

/**
 * User-facing reason for a failed API call.
 *
 * The backend wraps errors as `{error: {detail}}`; plain FastAPI errors use a top-level
 * `detail`, which is a list for validation errors. Falls back to `fallback`, then to the
 * error's own message.
 */
export function getApiErrorMessage(error: unknown, fallback?: string): string {
  const err = error as
    { response?: { status?: number; data?: ApiErrorBody }; message?: unknown } | null | undefined
  const data = err?.response?.data
  const body = typeof data?.error === 'object' ? data.error : undefined
  const first = Array.isArray(data?.detail)
    ? (data.detail[0] as { msg?: unknown } | undefined)
    : undefined
  return (
    text(body?.detail) ??
    text(body?.message) ??
    text(data?.detail) ??
    text(first?.msg) ??
    (err?.response?.status === 429
      ? 'Too many requests. Please wait a minute and try again.'
      : undefined) ??
    fallback ??
    text(err?.message) ??
    'Request failed'
  )
}
