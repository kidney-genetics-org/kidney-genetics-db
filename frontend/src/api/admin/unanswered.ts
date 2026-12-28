import { isAxiosError } from 'axios'

/**
 * Whether a request got no answer from the API: the connection was lost or the proxy gave up
 * waiting (504). A long job may still be running then, so it must not be called failed.
 */
export function isUnanswered(error: unknown): boolean {
  // The API composables wrap the original error as `cause`
  const original = isAxiosError(error) ? error : (error as { cause?: unknown } | null)?.cause
  return isAxiosError(original) && (!original.response || original.response.status === 504)
}
