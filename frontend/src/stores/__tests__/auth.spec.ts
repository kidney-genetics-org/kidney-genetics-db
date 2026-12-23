/**
 * Auth Store Tests
 *
 * Tests for authentication state management:
 * - Initial state
 * - Login success/failure
 * - Logout behavior
 * - Initialize with silent refresh
 * - isAdmin / hasRole computed properties
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

// Stub window.logService before store import
vi.stubGlobal('logService', {
  debug: vi.fn(),
  info: vi.fn(),
  warn: vi.fn(),
  error: vi.fn(),
  critical: vi.fn()
})

// Mock the auth API module
vi.mock('@/api/auth', () => ({
  login: vi.fn(),
  logout: vi.fn(),
  getCurrentUser: vi.fn(),
  refreshToken: vi.fn(),
  requestPasswordReset: vi.fn(),
  resetPassword: vi.fn(),
  changePassword: vi.fn(),
  registerUser: vi.fn(),
  getAllUsers: vi.fn(),
  updateUser: vi.fn(),
  deleteUser: vi.fn(),
  default: {}
}))

// Mock the client module
vi.mock('@/api/client', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn()
  },
  setClientAccessToken: vi.fn(),
  getClientAccessToken: vi.fn()
}))

import * as authApi from '@/api/auth'
import { useAuthStore } from '@/stores/auth'
import type { User } from '@/types/auth'

const mockAuthApi = authApi as {
  login: ReturnType<typeof vi.fn>
  logout: ReturnType<typeof vi.fn>
  getCurrentUser: ReturnType<typeof vi.fn>
  refreshToken: ReturnType<typeof vi.fn>
  getAllUsers: ReturnType<typeof vi.fn>
  registerUser: ReturnType<typeof vi.fn>
}

const mockAdminUser: User = {
  id: 1,
  email: 'admin@example.com',
  username: 'admin',
  role: 'admin',
  is_active: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z'
}

const mockCuratorUser: User = {
  id: 2,
  email: 'curator@example.com',
  username: 'curator',
  role: 'curator',
  is_active: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z'
}

describe('useAuthStore', () => {
  beforeEach(() => {
    // Fresh Pinia for each test
    setActivePinia(createPinia())
    vi.clearAllMocks()

    // Clear localStorage
    localStorage.clear()
  })

  describe('initial state', () => {
    it('starts unauthenticated with null user and no tokens', () => {
      const store = useAuthStore()

      expect(store.user).toBeNull()
      expect(store.accessToken).toBeNull()
      expect(store.refreshToken).toBeNull()
      expect(store.isLoading).toBe(false)
      expect(store.error).toBeNull()
    })

    it('tokens are memory-only (not read from localStorage)', () => {
      localStorage.setItem('access_token', 'stored-access')
      localStorage.setItem('refresh_token', 'stored-refresh')

      const store = useAuthStore()

      // Tokens should be null — no longer read from localStorage
      expect(store.accessToken).toBeNull()
      expect(store.refreshToken).toBeNull()
    })

    it('isAuthenticated is false when user is null even with token', () => {
      const store = useAuthStore()
      store.accessToken = 'some-token'
      // user is null, so not authenticated
      expect(store.isAuthenticated).toBe(false)
    })
  })

  describe('login', () => {
    it('returns true and sets access token on successful login', async () => {
      mockAuthApi.login.mockResolvedValue({
        access_token: 'new-access',
        token_type: 'bearer'
      })
      mockAuthApi.getCurrentUser.mockResolvedValue(mockAdminUser)

      const store = useAuthStore()
      const result = await store.login('admin', 'password')

      expect(result).toBe(true)
      expect(store.accessToken).toBe('new-access')
      expect(store.user).toEqual(mockAdminUser)
      expect(store.error).toBeNull()
      // Access token should NOT be in localStorage
      expect(localStorage.getItem('access_token')).toBeNull()
    })

    it('keeps no token if the profile fails after a refresh replaced the token', async () => {
      const token = (nonce: number) =>
        `h.${window.btoa(JSON.stringify({ sub: 'admin', nonce })).replace(/=/g, '')}.s`
      const store = useAuthStore()
      mockAuthApi.login.mockResolvedValue({ access_token: token(1), token_type: 'bearer' })
      mockAuthApi.getCurrentUser.mockImplementation(async () => {
        store.accessToken = token(2)
        throw { response: { status: 503 } }
      })
      expect(await store.login('admin', 'password')).toBe(false)
      expect(store.accessToken).toBeNull()
    })

    it('returns false and sets error on failed login', async () => {
      mockAuthApi.login.mockRejectedValue({
        response: { data: { detail: 'Invalid credentials' } }
      })

      const store = useAuthStore()
      const result = await store.login('bad', 'creds')

      expect(result).toBe(false)
      expect(store.error).toBe('Invalid credentials')
      expect(store.user).toBeNull()
    })

    it('sets isLoading during login and resets after', async () => {
      let loadingDuringCall = false
      mockAuthApi.login.mockImplementation(async () => {
        loadingDuringCall = true
        return {
          access_token: 'tok',
          token_type: 'bearer'
        }
      })
      mockAuthApi.getCurrentUser.mockResolvedValue(mockAdminUser)

      const store = useAuthStore()
      const loginPromise = store.login('user', 'pass')

      // isLoading set synchronously before await resolves
      expect(store.isLoading).toBe(true)
      await loginPromise
      expect(loadingDuringCall).toBe(true)
      expect(store.isLoading).toBe(false)
    })
  })

  describe('computed getters', () => {
    it('isAdmin is true for admin user', async () => {
      mockAuthApi.login.mockResolvedValue({
        access_token: 'tok',
        token_type: 'bearer'
      })
      mockAuthApi.getCurrentUser.mockResolvedValue(mockAdminUser)

      const store = useAuthStore()
      await store.login('admin', 'pass')

      expect(store.isAdmin).toBe(true)
      expect(store.isCurator).toBe(true) // admin is also curator
    })

    it('isAdmin is false for curator user', async () => {
      mockAuthApi.login.mockResolvedValue({
        access_token: 'tok',
        token_type: 'bearer'
      })
      mockAuthApi.getCurrentUser.mockResolvedValue(mockCuratorUser)

      const store = useAuthStore()
      await store.login('curator', 'pass')

      expect(store.isAdmin).toBe(false)
      expect(store.isCurator).toBe(true)
    })

    it('hasRole returns true when role matches', async () => {
      mockAuthApi.login.mockResolvedValue({
        access_token: 'tok',
        token_type: 'bearer'
      })
      mockAuthApi.getCurrentUser.mockResolvedValue(mockAdminUser)

      const store = useAuthStore()
      await store.login('admin', 'pass')

      expect(store.hasRole('admin')).toBe(true)
      expect(store.hasRole(['admin', 'curator'])).toBe(true)
      expect(store.hasRole('curator')).toBe(false)
    })

    it('userRole returns "anonymous" when not logged in', () => {
      const store = useAuthStore()
      expect(store.userRole).toBe('anonymous')
    })
  })

  describe('initialize', () => {
    it('skips refresh when no prior session exists (no stored user)', async () => {
      // No 'user' in localStorage → anonymous visitor, should not call refresh
      const store = useAuthStore()
      await store.initialize()

      expect(mockAuthApi.refreshToken).not.toHaveBeenCalled()
      expect(store.user).toBeNull()
      expect(store.accessToken).toBeNull()
    })

    it('restores user from localStorage and attempts silent refresh', async () => {
      localStorage.setItem('user', JSON.stringify(mockAdminUser))
      mockAuthApi.refreshToken.mockResolvedValue({ access_token: 'refreshed-token' })
      mockAuthApi.getCurrentUser.mockResolvedValue(mockAdminUser)

      const store = useAuthStore()
      await store.initialize()

      expect(store.user).toEqual(mockAdminUser)
      // Should attempt silent refresh via cookie
      expect(mockAuthApi.refreshToken).toHaveBeenCalled()
      expect(store.accessToken).toBe('refreshed-token')
    })

    it('clears auth state when silent refresh is rejected', async () => {
      localStorage.setItem('user', JSON.stringify(mockAdminUser))
      mockAuthApi.refreshToken.mockRejectedValue({ response: { status: 401 } })

      const store = useAuthStore()
      await store.initialize()

      // User should be cleared since the cookie is no longer valid
      expect(store.user).toBeNull()
      expect(store.accessToken).toBeNull()
    })

    it('keeps role getters false until accessToken arrives while exposing hasDisplaySession for zero-flash UI', async () => {
      localStorage.setItem('user', JSON.stringify(mockAdminUser))
      let resolveRefresh!: (_val: { access_token: string }) => void
      mockAuthApi.refreshToken.mockReturnValue(
        new Promise<{ access_token: string }>(resolve => {
          resolveRefresh = resolve
        })
      )
      mockAuthApi.getCurrentUser.mockResolvedValue(mockAdminUser)

      const store = useAuthStore()
      const initPromise = store.initialize()

      // Mid-refresh: cached user avoids Login flash, but API capability getters stay false (no 401s)
      expect(store.isInitializing).toBe(true)
      expect(store.hasDisplaySession).toBe(true)
      expect(store.displayCanReview).toBe(true)
      expect(store.isAuthenticated).toBe(false)
      expect(store.canReview).toBe(false)
      expect(store.isAdmin).toBe(false)

      resolveRefresh({ access_token: 'fresh-tok' })
      await initPromise

      expect(store.isInitializing).toBe(false)
      expect(store.isAuthenticated).toBe(true)
      expect(store.canReview).toBe(true)
      expect(store.isAdmin).toBe(true)
    })
  })

  // Same roles as the backend's REVIEWER_ROLES
  it.each([
    ['viewer', false],
    ['reviewer', true],
    ['curator', true],
    ['admin', true]
  ] as const)('canReview for a %s is %s', (role, expected) => {
    const store = useAuthStore()
    store.user = { ...mockCuratorUser, role }
    store.accessToken = 'tok'
    expect(store.canReview).toBe(expected)
    expect(store.displayCanReview).toBe(expected)
  })

  describe('changePassword', () => {
    it('signs the user out and sends them to login after a successful change (#290)', async () => {
      const realLocation = window.location
      const location = { href: '/profile' }
      vi.stubGlobal('location', location)
      const changePassword = authApi.changePassword as ReturnType<typeof vi.fn>
      changePassword.mockResolvedValue({})
      localStorage.setItem('user', JSON.stringify(mockAdminUser))

      const store = useAuthStore()
      store.user = mockAdminUser
      store.accessToken = 'token'
      expect(await store.changePassword('old', 'New-pass1!')).toBe(true)

      // The server has ended the session already and would answer 401
      expect(mockAuthApi.logout).not.toHaveBeenCalled()
      expect(store.isAuthenticated).toBe(false)
      expect(localStorage.getItem('user')).toBeNull()
      expect(location.href).toBe('/login?reason=password_changed')
      vi.stubGlobal('location', realLocation)
    })

    it('keeps the session when the change fails', async () => {
      const changePassword = authApi.changePassword as ReturnType<typeof vi.fn>
      changePassword.mockRejectedValue({ response: { data: { detail: 'Wrong password' } } })

      const store = useAuthStore()
      store.user = mockAdminUser
      store.accessToken = 'token'
      expect(await store.changePassword('bad', 'New-pass1!')).toBe(false)

      expect(store.error).toBe('Wrong password')
      expect(store.isAuthenticated).toBe(true)
      expect(mockAuthApi.logout).not.toHaveBeenCalled()
    })
  })

  describe('clearError', () => {
    it('clears error state', async () => {
      mockAuthApi.login.mockRejectedValue({
        response: { data: { detail: 'Bad credentials' } }
      })

      const store = useAuthStore()
      await store.login('bad', 'creds')
      expect(store.error).toBe('Bad credentials')

      store.clearError()
      expect(store.error).toBeNull()
    })
  })
})
