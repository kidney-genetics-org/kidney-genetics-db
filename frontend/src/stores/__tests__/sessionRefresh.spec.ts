/**
 * Real auth store + real API client with a fake HTTP adapter: only a definite 401/403 from
 * /auth/refresh may end a session.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import axios, { AxiosError, type AxiosAdapter, type AxiosResponse } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import apiClient, { setClientAccessToken } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

const reviewer = { id: 7, username: 'rev', email: 'r@example.org', role: 'reviewer' }

/** Status (or 'offline') for the next refresh calls; the last entry repeats */
let refreshResults: (number | 'offline')[]
let refreshCalls: number

const adapter: AxiosAdapter = async config => {
  const respond = (status: number, data: unknown) => {
    const response = { status, data, headers: {}, config, statusText: '' } as AxiosResponse
    if (status < 400) return response
    throw new AxiosError(`Request failed with status code ${status}`, '', config, null, response)
  }
  if (config.url?.endsWith('/api/auth/refresh')) {
    const result = refreshResults[Math.min(refreshCalls++, refreshResults.length - 1)]
    if (result === 'offline') throw new AxiosError('Network Error', 'ERR_NETWORK', config)
    return respond(result, result < 400 ? { access_token: 'fresh' } : { detail: 'refresh failed' })
  }
  if (config.url === '/api/auth/me' || config.url === '/api/reviews') {
    return config.headers.Authorization === 'Bearer fresh'
      ? respond(200, reviewer)
      : respond(401, { detail: 'Token expired' })
  }
  return respond(200, {})
}

const realLocation = window.location
let location: { href: string }

beforeEach(() => {
  setActivePinia(createPinia())
  setClientAccessToken(null)
  localStorage.clear()
  localStorage.setItem('user', JSON.stringify(reviewer))
  axios.defaults.adapter = adapter
  apiClient.defaults.adapter = adapter
  refreshCalls = 0
  location = { href: 'unchanged' }
  vi.stubGlobal('location', location)
})

afterEach(() => {
  vi.useRealTimers()
  vi.stubGlobal('location', realLocation)
})

function signedInStore() {
  const store = useAuthStore()
  store.user = reviewer as never
  store.accessToken = 'expired'
  return store
}

describe('refresh during a session', () => {
  it.each([502, 429, 'offline'] as const)(
    'keeps the session on %s and succeeds on a later request',
    async failure => {
      refreshResults = [failure, 200]
      const store = signedInStore()

      const error = await apiClient.post('/api/reviews', {}).catch(e => e)
      expect(error.response?.status).toBe(failure === 'offline' ? undefined : failure)
      expect(store.user).toEqual(reviewer)
      expect(store.isAuthenticated).toBe(true)
      expect(localStorage.getItem('user')).not.toBeNull()
      expect(location.href).toBe('unchanged')

      await expect(apiClient.post('/api/reviews', {})).resolves.toMatchObject({ status: 200 })
      expect(store.accessToken).toBe('fresh')
      expect(refreshCalls).toBe(2)
    }
  )

  it('does not sign out when loading the profile hits a temporary refresh failure', async () => {
    refreshResults = [503]
    const store = signedInStore()
    await store.fetchCurrentUser()
    expect(store.user).toEqual(reviewer)
    expect(location.href).toBe('unchanged')
  })

  it.each([401, 403])('ends the session on %s', async status => {
    refreshResults = [status]
    const store = signedInStore()

    const error = await apiClient.post('/api/reviews', {}).catch(e => e)
    expect(error.response.status).toBe(401)
    await vi.waitFor(() => expect(location.href).toBe('/'))
    expect(store.user).toBeNull()
    expect(store.accessToken).toBeNull()
    expect(localStorage.getItem('user')).toBeNull()
  })
})

describe('refresh on page load', () => {
  beforeEach(() => vi.useFakeTimers())

  it('retries a short outage before the auth guards decide', async () => {
    refreshResults = [502, 200]
    const store = useAuthStore()
    const init = store.initialize()
    await vi.advanceTimersByTimeAsync(1_000)
    await init
    expect(store.isAuthenticated).toBe(true)
    expect(refreshCalls).toBe(2)
  })

  it('keeps the stored user during a longer outage and restores the session afterwards', async () => {
    refreshResults = ['offline', 502, 429, 502, 200]
    const store = useAuthStore()
    const init = store.initialize()
    await vi.advanceTimersByTimeAsync(4_000)
    await init

    expect(refreshCalls).toBe(3)
    expect(store.isAuthenticated).toBe(false)
    expect(store.hasDisplaySession).toBe(false)
    expect(localStorage.getItem('user')).not.toBeNull()

    await vi.advanceTimersByTimeAsync(40_000)
    expect(refreshCalls).toBe(5)
    expect(store.isAuthenticated).toBe(true)
  })

  it('gives up after a bounded number of attempts', async () => {
    refreshResults = [502]
    void useAuthStore().initialize()
    await vi.advanceTimersByTimeAsync(3_600_000)
    expect(refreshCalls).toBe(8)
    expect(localStorage.getItem('user')).not.toBeNull()
  })

  it('stops retrying once the user signed in', async () => {
    refreshResults = [502]
    const store = useAuthStore()
    void store.initialize()
    await vi.advanceTimersByTimeAsync(4_000)
    store.accessToken = 'from-login'
    await vi.advanceTimersByTimeAsync(3_600_000)
    expect(refreshCalls).toBe(3)
    expect(store.accessToken).toBe('from-login')
  })

  it.each([401, 403])('forgets the stored user on %s without retrying', async status => {
    refreshResults = [status]
    const store = useAuthStore()
    await store.initialize()
    await vi.advanceTimersByTimeAsync(3_600_000)
    expect(refreshCalls).toBe(1)
    expect(store.user).toBeNull()
    expect(localStorage.getItem('user')).toBeNull()
  })
})
