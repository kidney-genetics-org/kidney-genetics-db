/**
 * Authentication Store
 * Manages user authentication state and operations
 * Following Pinia best practices and Vue 3 composition API
 */

import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import type { User, UserRole } from '@/types/auth'
import * as authApi from '@/api/auth'
import { setClientAccessToken } from '@/api/client'
import { getApiErrorMessage } from '@/utils/apiError'
import { tokenSubject } from '@/utils/accessToken'
import { isSessionRejected } from '@/utils/sessionErrors'

// Page-load refresh when the API is temporarily unreachable (restart, 429, offline): the first
// waits hold back the auth guards, the later ones run in the background and then give up.
const INITIAL_RETRY_DELAYS_MS = [1_000, 3_000]
const BACKGROUND_RETRY_DELAYS_MS = [10_000, 30_000, 60_000, 120_000, 300_000]

// Roles that can be assigned expert reviews (backend: REVIEWER_ROLES in app/models/user.py)
const REVIEWER_ROLES: UserRole[] = ['reviewer', 'curator', 'admin']

/** Remove a browser storage entry; blocked storage has nothing to remove */
function forget(storage: 'localStorage' | 'sessionStorage', key: string): void {
  try {
    window[storage].removeItem(key)
  } catch {
    // Storage unavailable
  }
}

/**
 * Tell the app that the user signed out on purpose. Unsent review drafts are confidential and
 * go now, in every tab (stores/reviewDrafts.ts); an expired session keeps them.
 */
function announceSignOut(): void {
  forget('sessionStorage', 'kgdb-review-drafts')
  try {
    localStorage.setItem('kgdb-signed-out', String(Date.now()))
  } catch {
    // Storage unavailable: other tabs keep their drafts until they are closed
  }
  window.dispatchEvent(new CustomEvent('auth:signed-out'))
}

// Module-level references to deduplicate window listeners across Pinia instances / HMR
let _activeLogoutHandler: (() => void) | null = null
let _activeRefreshHandler: ((_e: Event) => void) | null = null
let _activeUserChangedHandler: (() => void) | null = null
let _activeStorageHandler: ((_e: Event) => void) | null = null

export const useAuthStore = defineStore('auth', () => {
  // State - using refs for reactivity
  // Access token is memory-only (not persisted to localStorage)
  // Refresh token is now in HttpOnly cookie — not accessible from JS
  const user = ref<User | null>(null)
  const accessToken = ref<string | null>(null)
  const refreshToken = ref<string | null>(null)
  const isLoading = ref(false)
  const isInitializing = ref(false)
  const error = ref<string | null>(null)

  function setSessionHtmlClass(active: boolean): void {
    if (typeof document !== 'undefined') {
      document.documentElement.classList.toggle('has-session', active)
    }
  }

  // Tracks whether initialize() has completed (awaited by router guard)
  let _initResolve: (() => void) | null = null
  const initReady: Promise<void> = new Promise(resolve => {
    _initResolve = resolve
  })

  // Getters - computed properties
  // Role/capability getters require isAuthenticated (valid access token + user) so
  // authenticated API watchers never fire prematurely without a Bearer header on reload.
  const isAuthenticated = computed<boolean>(() => !!accessToken.value && !!user.value)
  const hasDisplaySession = computed<boolean>(
    () => isAuthenticated.value || (isInitializing.value && !!user.value)
  )
  const displayIsReviewer = computed<boolean>(
    () => hasDisplaySession.value && user.value?.role === 'reviewer'
  )
  const hasReviewerRole = computed<boolean>(
    () => !!user.value && REVIEWER_ROLES.includes(user.value.role)
  )
  const displayCanReview = computed<boolean>(() => hasDisplaySession.value && hasReviewerRole.value)
  const isAdmin = computed<boolean>(() => isAuthenticated.value && user.value?.role === 'admin')
  const isCurator = computed<boolean>(
    () => isAuthenticated.value && (user.value?.role === 'curator' || user.value?.role === 'admin')
  )
  const isReviewer = computed<boolean>(
    () => isAuthenticated.value && user.value?.role === 'reviewer'
  )
  const canReview = computed<boolean>(() => isAuthenticated.value && hasReviewerRole.value)
  const userRole = computed<UserRole | 'anonymous'>(() => user.value?.role ?? 'anonymous')
  const userPermissions = computed<string[]>(() => [])

  // Check if user has specific permission
  // eslint-disable-next-line no-unused-vars
  const hasPermission = computed<(permission: string) => boolean>(() => (permission: string) => {
    return userPermissions.value.includes(permission)
  })

  // Check if user has any of the required roles
  // eslint-disable-next-line no-unused-vars
  const hasRole = computed<(role: UserRole | UserRole[]) => boolean>(
    () => (role: UserRole | UserRole[]) => {
      if (!user.value) return false
      if (Array.isArray(role)) {
        return role.includes(user.value.role)
      }
      return user.value.role === role
    }
  )

  // Actions

  /**
   * Start the session of whoever `token` belongs to; nothing of a previous user may remain.
   * False if the user could not be loaded: a token alone is neither signed in nor signed out.
   */
  async function startSession(token: string): Promise<boolean> {
    user.value = null
    forget('localStorage', 'user')
    // Access token in memory only (refresh token is in HttpOnly cookie)
    accessToken.value = token
    await fetchCurrentUser()
    if (user.value) return true
    // Also a token that a refresh has replaced meanwhile
    if (accessToken.value && tokenSubject(accessToken.value) === tokenSubject(token)) {
      accessToken.value = null
      dropSession()
    }
    error.value = 'Your profile could not be loaded. Please sign in again.'
    return false
  }

  /**
   * End the session in this tab only: another tab signed out or signed in someone else, so the
   * refresh cookie and the stored user are no longer ours to clear.
   */
  function leaveSession(): void {
    user.value = null
    accessToken.value = null
    forget('sessionStorage', 'kgdb-reviews-cache')
    setSessionHtmlClass(false)
    window.location.href = '/'
  }

  /**
   * Login user with credentials
   * @param username - Username or email
   * @param password - Password
   * @returns Success status
   */
  async function login(username: string, password: string): Promise<boolean> {
    isLoading.value = true
    error.value = null

    try {
      const response = await authApi.login(username, password)
      return await startSession(response.access_token)
    } catch (err: unknown) {
      // No response at all means the request never reached the API
      error.value = (err as { response?: unknown }).response
        ? getApiErrorMessage(err, 'Login failed')
        : 'Could not reach the sign-in service. Check your connection and try again.'
      window.logService.error('Login error:', err)
      return false
    } finally {
      isLoading.value = false
    }
  }

  let _loggingOut = false

  /**
   * Logout current user
   * @param redirectTo - Page to load after local state is cleared
   * @param expired - The session ended by itself; the user did not ask to sign out
   */
  async function logout(redirectTo = '/', expired = false): Promise<void> {
    if (!expired) {
      // Also when an expired session is just being ended. The stored user goes first: other
      // tabs reload on the announcement and must not restore the session from it.
      forget('localStorage', 'user')
      announceSignOut()
    }
    if (_loggingOut) return
    _loggingOut = true
    try {
      // Call logout endpoint only when we hold an access token
      if (accessToken.value) {
        await authApi.logout()
      }
    } catch (err: unknown) {
      // Continue with logout even if request fails
      window.logService.error('Logout request failed:', err)
    } finally {
      // Clear local state (refresh token cookie is cleared by server)
      user.value = null
      accessToken.value = null
      refreshToken.value = null
      isInitializing.value = false
      forget('localStorage', 'user')
      forget('sessionStorage', 'kgdb-reviews-cache')
      setSessionHtmlClass(false)
      _loggingOut = false

      window.location.href = redirectTo
    }
  }

  /**
   * Fetch current user information
   */
  async function fetchCurrentUser(): Promise<void> {
    if (!accessToken.value) return
    const subject = tokenSubject(accessToken.value)
    // Another tab or a new sign-in may end this session while the request is in flight
    const isCurrent = () => !!accessToken.value && tokenSubject(accessToken.value) === subject

    try {
      const userData = await authApi.getCurrentUser()
      if (!isCurrent()) return
      user.value = userData
      localStorage.setItem('user', JSON.stringify(userData))
      setSessionHtmlClass(true)
    } catch (err: unknown) {
      window.logService.error('Failed to fetch user:', err)
      // If fetch fails, token might be invalid
      const apiErr = err as { response?: { status?: number } }
      if (apiErr.response?.status === 401 && isCurrent()) {
        await logout('/', true)
      }
    }
  }

  /** User of the last session in this browser; unreadable data counts as none */
  function readStoredUser(json?: string): User | null {
    try {
      return JSON.parse(json ?? localStorage.getItem('user') ?? 'null') as User | null
    } catch {
      return null
    }
  }

  /**
   * Silent refresh: get an access token for the stored user from the HttpOnly cookie.
   * Only a definite rejection forgets the user; 'unavailable' means try again later.
   */
  async function restoreSession(): Promise<'restored' | 'rejected' | 'unavailable'> {
    const userBefore = readStoredUser()
    try {
      const response = await authApi.refreshToken()
      // The user signed in while this was in flight: their action wins
      if (accessToken.value) return 'restored'
      const storedUser = readStoredUser()
      if (!storedUser) return dropSession() // signed out in another tab
      // Another tab is signing someone in: cookie and stored user agree on the next try
      const subject = tokenSubject(response.access_token)
      if (subject && subject !== storedUser.username) return 'unavailable'
      user.value = storedUser
      accessToken.value = response.access_token
      setSessionHtmlClass(true)
      // Refresh profile metadata in parallel instead of blocking route data on /auth/me
      void fetchCurrentUser()
      return 'restored'
    } catch (err: unknown) {
      if (accessToken.value) return 'restored'
      const storedUser = readStoredUser()
      const replaced = !!storedUser && storedUser.id !== userBefore?.id
      return isSessionRejected(err) && !replaced ? dropSession() : 'unavailable'
    }
  }

  function dropSession(): 'rejected' {
    user.value = null
    forget('localStorage', 'user')
    forget('sessionStorage', 'kgdb-reviews-cache')
    setSessionHtmlClass(false)
    return 'rejected'
  }

  let _endRetryWait = () => {}

  /** Wait before the next try; a sign-in ends the wait, because nothing is left to restore */
  function waitForRetry(ms: number): Promise<void> {
    return new Promise(resolve => {
      const timer = setTimeout(resolve, ms)
      _endRetryWait = () => {
        clearTimeout(timer)
        resolve()
      }
    })
  }

  async function restoreSessionInBackground(): Promise<void> {
    for (const delay of BACKGROUND_RETRY_DELAYS_MS) {
      await waitForRetry(delay)
      if (accessToken.value || !localStorage.getItem('user')) return
      if ((await restoreSession()) !== 'unavailable') return
    }
  }

  /**
   * Initialize auth state — attempts silent refresh only if a prior session exists.
   *
   * A stored 'user' in localStorage signals the user was previously logged in,
   * meaning an HttpOnly refresh cookie may still be valid. Without this guard,
   * every anonymous page load would fire a failing POST /api/auth/refresh.
   */
  async function initialize(): Promise<void> {
    try {
      const storedUser = readStoredUser()
      if (!storedUser) {
        setSessionHtmlClass(false)
        // Never logged in — skip the network request entirely
        return
      }

      // Restore cached user as optimistic display state while we verify the session
      user.value = storedUser
      isInitializing.value = true
      setSessionHtmlClass(true)

      let outcome = await restoreSession()
      for (const delay of INITIAL_RETRY_DELAYS_MS) {
        if (outcome !== 'unavailable') break
        await waitForRetry(delay)
        if (accessToken.value) break
        outcome = await restoreSession()
      }
      if (outcome === 'unavailable' && !accessToken.value) {
        // The cookie may still be valid: keep the stored user for the next try, but show
        // the signed-out UI meanwhile
        user.value = null
        setSessionHtmlClass(false)
        void restoreSessionInBackground()
      }
    } finally {
      isInitializing.value = false
      // Signal that initialization is complete (router guard awaits this)
      _initResolve?.()
    }
  }

  /**
   * Request password reset
   * @param email - User email
   */
  async function requestPasswordReset(email: string): Promise<boolean> {
    isLoading.value = true
    error.value = null

    try {
      await authApi.requestPasswordReset(email)
      return true
    } catch (err: unknown) {
      error.value = getApiErrorMessage(err, 'Failed to send reset email')
      return false
    } finally {
      isLoading.value = false
    }
  }

  /**
   * Reset password with token
   * @param token - Reset token
   * @param newPassword - New password
   */
  async function resetPassword(token: string, newPassword: string): Promise<boolean> {
    isLoading.value = true
    error.value = null

    try {
      await authApi.resetPassword(token, newPassword)
      return true
    } catch (err: unknown) {
      error.value = getApiErrorMessage(err, 'Failed to reset password')
      return false
    } finally {
      isLoading.value = false
    }
  }

  /**
   * Change password for current user
   * @param currentPassword - Current password
   * @param newPassword - New password
   */
  async function changePassword(currentPassword: string, newPassword: string): Promise<boolean> {
    isLoading.value = true
    error.value = null

    try {
      await authApi.changePassword(currentPassword, newPassword)
      // The new password ended this session on the server: no logout request, sign in again now
      accessToken.value = null
      await logout('/login?reason=password_changed')
      return true
    } catch (err: unknown) {
      error.value = getApiErrorMessage(err, 'Failed to change password')
      return false
    } finally {
      isLoading.value = false
    }
  }

  // Admin actions

  /**
   * Register new user (admin only)
   * @param userData - User registration data
   */
  async function registerUser(userData: Record<string, unknown>): Promise<User> {
    if (!isAdmin.value) {
      throw new Error('Admin access required')
    }

    isLoading.value = true
    error.value = null

    try {
      const newUser = await authApi.registerUser(userData)
      return newUser
    } catch (err: unknown) {
      error.value = getApiErrorMessage(err, 'Failed to register user')
      throw err
    } finally {
      isLoading.value = false
    }
  }

  /**
   * Get all users (admin only)
   */
  async function getAllUsers(): Promise<User[]> {
    if (!isAdmin.value) {
      throw new Error('Admin access required')
    }

    return await authApi.getAllUsers()
  }

  /**
   * Update user (admin only)
   * @param userId - User ID
   * @param updates - User updates
   */
  async function updateUser(userId: number, updates: Partial<User>): Promise<User> {
    if (!isAdmin.value) {
      throw new Error('Admin access required')
    }

    return await authApi.updateUser(userId, updates)
  }

  /**
   * Delete user (admin only)
   * @param userId - User ID
   */
  async function deleteUser(userId: number): Promise<{ detail: string }> {
    if (!isAdmin.value) {
      throw new Error('Admin access required')
    }

    return await authApi.deleteUser(userId)
  }

  /**
   * Clear error state
   */
  function clearError(): void {
    error.value = null
  }

  // Sync access token to API client module-level variable immediately (before next tick)
  watch(
    accessToken,
    newToken => {
      setClientAccessToken(newToken)
      if (newToken) _endRetryWait()
    },
    { flush: 'sync' }
  )

  // Listen for token-refresh and logout events from API client (deduplicated per window)
  if (typeof window !== 'undefined') {
    if (_activeLogoutHandler) {
      window.removeEventListener('auth:logout', _activeLogoutHandler)
    }
    if (_activeRefreshHandler) {
      window.removeEventListener('auth:token-refreshed', _activeRefreshHandler)
    }
    if (_activeUserChangedHandler) {
      window.removeEventListener('auth:user-changed', _activeUserChangedHandler)
    }
    if (_activeStorageHandler) {
      window.removeEventListener('storage', _activeStorageHandler)
    }
    _activeUserChangedHandler = leaveSession
    // Another tab signed out, or signed in a different user
    _activeStorageHandler = (event: Event) => {
      const { key, newValue } = event as Event & { key: string | null; newValue: string | null }
      if (!user.value || !newValue) return
      const switched = key === 'user' && readStoredUser(newValue)?.id !== user.value.id
      if (key === 'kgdb-signed-out' || switched) leaveSession()
    }
    _activeLogoutHandler = () => {
      accessToken.value = null
      void logout('/', true)
    }
    _activeRefreshHandler = (event: Event) => {
      const token = (event as CustomEvent<string>).detail
      if (typeof token === 'string') {
        accessToken.value = token
      }
    }
    window.addEventListener('auth:logout', _activeLogoutHandler)
    window.addEventListener('auth:token-refreshed', _activeRefreshHandler)
    window.addEventListener('auth:user-changed', _activeUserChangedHandler)
    window.addEventListener('storage', _activeStorageHandler)
  }

  async function completeOAuthLogin(code: string): Promise<boolean> {
    isLoading.value = true
    error.value = null
    try {
      const response = await authApi.exchangeOAuthCode(code)
      return await startSession(response.access_token)
    } catch (err: unknown) {
      error.value = getApiErrorMessage(err, 'Federated sign-in failed')
      window.logService.error('OAuth login exchange error:', err)
      return false
    } finally {
      isLoading.value = false
    }
  }

  async function updateProfile(updates: {
    orcid?: string | null
    affiliation?: string | null
    display_consent?: boolean
  }): Promise<User> {
    const updated = await authApi.updateProfile(updates)
    user.value = updated
    return updated
  }

  // Return store properties and methods
  return {
    // State
    user,
    accessToken,
    refreshToken,
    isLoading,
    isInitializing,
    error,

    // Getters
    isAuthenticated,
    hasDisplaySession,
    displayIsReviewer,
    displayCanReview,
    isAdmin,
    isCurator,
    isReviewer,
    canReview,
    userRole,
    userPermissions,
    hasPermission,
    hasRole,

    // Actions
    login,
    completeOAuthLogin,
    logout,
    fetchCurrentUser,
    updateProfile,
    initialize,
    initReady,
    requestPasswordReset,
    resetPassword,
    changePassword,
    registerUser,
    getAllUsers,
    updateUser,
    deleteUser,
    clearError
  }
})
