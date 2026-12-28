/**
 * Whether a failed `/api/auth/refresh` means the session is over.
 *
 * Only 401/403 say so. A network error, 429 or 5xx says nothing about the 7-day refresh
 * cookie, so the caller must keep the session and may try again later.
 */
export function isSessionRejected(error: unknown): boolean {
  const status = (error as { response?: { status?: number } } | null)?.response?.status
  return status === 401 || status === 403
}
