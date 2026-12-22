/** Response bodies the API can return for a failed request. */
interface ApiErrorBody {
  error?: { detail?: unknown; message?: unknown }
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
  const err = error as { response?: { data?: ApiErrorBody }; message?: unknown } | null | undefined
  const data = err?.response?.data
  const first = Array.isArray(data?.detail)
    ? (data.detail[0] as { msg?: unknown } | undefined)
    : undefined
  return (
    text(data?.error?.detail) ??
    text(data?.error?.message) ??
    text(data?.detail) ??
    text(first?.msg) ??
    fallback ??
    text(err?.message) ??
    'Request failed'
  )
}
