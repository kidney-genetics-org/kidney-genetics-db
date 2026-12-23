/**
 * Several tabs share the refresh cookie and localStorage. Real auth store + real API client
 * with a fake API: a tab must never act as a user other than the one it shows.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import axios, { AxiosError, type AxiosAdapter, type AxiosResponse } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import apiClient, { setClientAccessToken } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { tokenSubject } from '@/utils/accessToken'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

const alice = { id: 1, username: 'älice', email: 'a@example.org', role: 'reviewer' }
const bob = { id: 2, username: 'bob', email: 'b@example.org', role: 'reviewer' }

function token(sub: string, state: 'valid' | 'expired' = 'valid'): string {
  const bytes = new window.TextEncoder().encode(JSON.stringify({ sub, state }))
  const payload = window.btoa(String.fromCharCode(...bytes))
  return `h.${payload.replace(/\+/g, '-').replace(/\//g, '_').replace(/=/g, '')}.s`
}

/** Whose refresh cookie the browser holds */
let cookie: typeof alice | null
/** Users the API recorded reviews for */
let reviews: (string | null)[]
let logoutCalls: number
let meStatus: number
/** Runs while the named request is in flight, after the API has read cookie and token */
let during: Record<string, () => void>

const adapter: AxiosAdapter = async config => {
  const path = new URL(config.url!, 'http://x').pathname
  const bearer = String(config.headers.Authorization ?? '').replace('Bearer ', '')
  const valid = [alice, bob].find(u => bearer === token(u.username))
  const owner = cookie
  during[path]?.()
  const respond = (status: number, data: unknown) => {
    const response = { status, data, headers: {}, config, statusText: '' } as AxiosResponse
    if (status < 400) return response
    throw new AxiosError(`status ${status}`, '', config, null, response)
  }
  if (path === '/api/auth/refresh') {
    return owner ? respond(200, { access_token: token(owner.username) }) : respond(401, {})
  }
  if (['/api/auth/login', '/api/auth/oauth/exchange'].includes(path))
    return respond(200, { access_token: token('bob') })
  if (path === '/api/auth/logout') {
    logoutCalls++
    return respond(200, {})
  }
  if (!valid) return respond(401, {})
  if (path === '/api/auth/me') return respond(meStatus, valid)
  reviews.push(valid.username)
  return respond(200, {})
}

const realLocation = window.location
let location: { href: string }

const otherTabWrites = (key: string, newValue: string | null) =>
  window.dispatchEvent(new window.StorageEvent('storage', { key, newValue }))
const bobSignsInElsewhere = () => {
  cookie = bob
  localStorage.setItem('user', JSON.stringify(bob))
  otherTabWrites('user', JSON.stringify(bob))
}
const signOutElsewhere = () => {
  cookie = null
  localStorage.removeItem('user')
  otherTabWrites('user', null)
  otherTabWrites('kgdb-signed-out', '1')
}

function aliceTab(state: 'valid' | 'expired' = 'valid') {
  const store = useAuthStore()
  store.user = alice as never
  store.accessToken = token(alice.username, state)
  return store
}

beforeEach(() => {
  setActivePinia(createPinia())
  setClientAccessToken(null)
  localStorage.clear()
  localStorage.setItem('user', JSON.stringify(alice))
  axios.defaults.adapter = adapter
  apiClient.defaults.adapter = adapter
  cookie = alice
  reviews = []
  logoutCalls = 0
  meStatus = 200
  during = {}
  location = { href: 'unchanged' }
  vi.stubGlobal('location', location)
})

afterEach(() => {
  vi.useRealTimers()
  vi.stubGlobal('location', realLocation)
})

function expectLeft(store: ReturnType<typeof useAuthStore>) {
  expect(store.user).toBeNull()
  expect(store.accessToken).toBeNull()
  expect(document.documentElement.classList.contains('has-session')).toBe(false)
  expect(location.href).toBe('/')
  expect(logoutCalls).toBe(0) // would sign the other user out
}

it('reads the username from an access token', () => {
  expect(tokenSubject(token('älice'))).toBe('älice')
  expect(tokenSubject('opaque')).toBeNull()
  expect(tokenSubject(null)).toBeNull()
})

describe('changes in another tab', () => {
  it('ends this session when the user signs out there', () => {
    const store = aliceTab()
    signOutElsewhere()
    expectLeft(store)
  })

  it('ends this session when someone else signs in there', () => {
    const store = aliceTab()
    bobSignsInElsewhere()
    expectLeft(store)
    expect(JSON.parse(localStorage.getItem('user')!)).toEqual(bob)
  })

  it.each([
    ['the same user is stored again', 'user', JSON.stringify({ ...alice, orcid: 'x' })],
    ['the stored user is removed', 'user', null],
    ['something else is stored', 'kgdb-color-mode', 'dark']
  ])('keeps this session when %s', (_, key, value) => {
    const store = aliceTab()
    otherTabWrites(key, value)
    expect(store.isAuthenticated).toBe(true)
    expect(location.href).toBe('unchanged')
  })
})

describe('a tab that missed the change', () => {
  it("does not send a review with the other user's token", async () => {
    const store = aliceTab('expired')
    cookie = bob
    localStorage.setItem('user', JSON.stringify(bob))
    await expect(apiClient.post('/api/reviews', {})).rejects.toThrow('Another user signed in')
    expect(reviews).toEqual([])
    expectLeft(store)
    expect(JSON.parse(localStorage.getItem('user')!)).toEqual(bob)
  })

  it('still refreshes for the same user', async () => {
    aliceTab('expired')
    await apiClient.post('/api/reviews', {})
    expect(reviews).toEqual(['älice'])
  })
})

describe('a change while a request is in flight', () => {
  it.each([
    ['sign-out', signOutElsewhere],
    ['other user', bobSignsInElsewhere]
  ])('does not restore the session from a refresh (%s)', async (_, change) => {
    const store = aliceTab('expired')
    during['/api/auth/refresh'] = change
    await expect(apiClient.post('/api/reviews', {})).rejects.toThrow()
    expect(reviews).toEqual([])
    expectLeft(store)
  })

  it('does not bring the user back from a profile request', async () => {
    const store = aliceTab()
    during['/api/auth/me'] = bobSignsInElsewhere
    await store.fetchCurrentUser()
    expectLeft(store)
    expect(JSON.parse(localStorage.getItem('user')!)).toEqual(bob)
  })

  it('does not restore a page load after a sign-out', async () => {
    const store = useAuthStore()
    // The stored user is gone but this tab has not received the event
    during['/api/auth/refresh'] = () => localStorage.removeItem('user')
    await store.initialize()
    expect(store.user).toBeNull()
    expect(store.accessToken).toBeNull()
    expect(document.documentElement.classList.contains('has-session')).toBe(false)
  })

  it.each([
    ['gets the old token', alice],
    ['is rejected', null]
  ])('restores the new user when the page-load refresh %s', async (_, oldCookie) => {
    vi.useFakeTimers()
    cookie = oldCookie
    const store = useAuthStore()
    during['/api/auth/refresh'] = () => {
      during = {}
      cookie = bob
      localStorage.setItem('user', JSON.stringify(bob))
    }
    const init = store.initialize()
    await vi.advanceTimersByTimeAsync(1_000)
    await init
    expect(store.user).toEqual(bob)
    expect(tokenSubject(store.accessToken)).toBe('bob')
  })
})

it.each([
  ['login', (store: ReturnType<typeof useAuthStore>) => store.login('bob', 'pw')],
  ['OAuth login', (store: ReturnType<typeof useAuthStore>) => store.completeOAuthLogin('code')]
])('fails and shows no previous user if the new user cannot be loaded (%s)', async (_, signIn) => {
  const store = aliceTab()
  document.documentElement.classList.add('has-session')
  meStatus = 503
  expect(await signIn(store)).toBe(false)
  expect(store.error).toContain('profile could not be loaded')
  expect(store.accessToken).toBeNull() // neither signed in nor half signed in
  expect(document.documentElement.classList.contains('has-session')).toBe(false)
  expect(store.user).toBeNull()
  expect(localStorage.getItem('user')).toBeNull()
})
