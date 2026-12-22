/**
 * Axios API client configuration
 *
 * Uses config.ts as single source of truth for API base URL.
 * - Dev (Vite): VITE_API_BASE_URL=http://localhost:8000
 * - Docker/prod: window._env_.API_BASE_URL="" (same-origin, nginx proxies /api/)
 */

import axios from 'axios'

import type { AxiosInstance, InternalAxiosRequestConfig, AxiosError } from 'axios'
import { config } from '@/config'
import { tokenSubject } from '@/utils/accessToken'
import { isSessionRejected } from '@/utils/sessionErrors'

/** Extended request config with retry flag */
interface RetryableRequestConfig extends InternalAxiosRequestConfig {
  _retry?: boolean
}

/** Response from token refresh endpoint */
interface TokenRefreshResponse {
  access_token: string
  token_type?: string
}

const API_BASE_URL = config.apiBaseUrl

// Module-level token storage (avoids circular dependency with auth store)
let _accessToken: string | null = null

// Single-flight refresh promise shared by concurrent 401 responses
let _refreshPromise: Promise<string> | null = null

/** Set the current access token (called by auth store) */
export function setClientAccessToken(token: string | null): void {
  _accessToken = token
}

/** Get the current access token */
export function getClientAccessToken(): string | null {
  return _accessToken
}

function refreshAccessTokenOnce(): Promise<string> {
  if (!_refreshPromise) {
    const subject = tokenSubject(_accessToken)
    // The session may end while the refresh is in flight (signed out here or in another tab)
    const isCurrent = () => !!_accessToken && tokenSubject(_accessToken) === subject
    _refreshPromise = axios
      .post<TokenRefreshResponse>(
        `${API_BASE_URL}/api/auth/refresh`,
        {},
        {
          withCredentials: true,
          headers: { 'X-Requested-With': 'XMLHttpRequest' }
        }
      )
      .then(response => {
        const { access_token } = response.data
        if (!isCurrent()) throw new Error('The session ended')
        if (tokenSubject(access_token) !== subject) {
          // Another user signed in in this browser and the cookie is theirs now
          _accessToken = null
          window.dispatchEvent(new CustomEvent('auth:user-changed'))
          throw new Error('Another user signed in in this browser')
        }
        _accessToken = access_token
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('auth:token-refreshed', { detail: access_token }))
        }
        return access_token
      })
      .catch(err => {
        // Session over: clear the token and dispatch logout ONCE for all waiters.
        // Anything else is temporary: keep the session, the next 401 refreshes again.
        if (isSessionRejected(err) && isCurrent()) {
          _accessToken = null
          localStorage.removeItem('user')
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('auth:logout'))
          }
        }
        throw err
      })
      .finally(() => {
        _refreshPromise = null
      })
  }
  return _refreshPromise
}

const apiClient: AxiosInstance = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json'
  },
  withCredentials: true
})

// Request interceptor for auth
apiClient.interceptors.request.use(
  (config: RetryableRequestConfig) => {
    if (_accessToken) {
      config.headers.Authorization = `Bearer ${_accessToken}`
    }
    // Add CSRF header for all requests
    config.headers['X-Requested-With'] = 'XMLHttpRequest'
    return config
  },
  (error: AxiosError) => Promise.reject(error)
)

// Response interceptor for error handling and token refresh
apiClient.interceptors.response.use(
  response => response,
  async (error: AxiosError) => {
    const originalRequest = error.config as RetryableRequestConfig

    // If 401 on an authenticated request, try to refresh via HttpOnly cookie.
    // Only attempt refresh if the request had an Authorization header (was authenticated),
    // to avoid spurious logouts from public endpoints that return 401.
    const hadAuthHeader = !!originalRequest?.headers?.Authorization
    if (
      error.response?.status === 401 &&
      originalRequest &&
      !originalRequest._retry &&
      hadAuthHeader &&
      _accessToken
    ) {
      originalRequest._retry = true

      try {
        // Single-flight refresh via HttpOnly cookie (shared by concurrent 401s)
        const access_token = await refreshAccessTokenOnce()

        // Retry original request with new token
        originalRequest.headers.Authorization = `Bearer ${access_token}`
        return apiClient(originalRequest)
      } catch (refreshError) {
        // Report the temporary failure, not the 401: callers treat a 401 as "signed out".
        // For a rejected session, logout was already dispatched inside refreshAccessTokenOnce.
        if (!isSessionRejected(refreshError)) return Promise.reject(refreshError)
      }
    }

    return Promise.reject(error)
  }
)

export default apiClient
