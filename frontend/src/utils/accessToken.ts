/**
 * Username an access token was issued to, or null if it is not a readable JWT.
 *
 * The refresh cookie is shared by all tabs, so a refresh can return the token of someone who
 * signed in elsewhere. This is a consistency check only; the API verifies the token.
 */
export function tokenSubject(token: string | null | undefined): string | null {
  try {
    const payload = token!.split('.')[1]!.replace(/-/g, '+').replace(/_/g, '/')
    const bytes = Uint8Array.from(window.atob(payload), char => char.charCodeAt(0))
    const { sub } = JSON.parse(new window.TextDecoder().decode(bytes)) as { sub?: unknown }
    return typeof sub === 'string' ? sub : null
  } catch {
    return null
  }
}
