/* eslint-disable vue/one-component-per-file -- tiny stub route components */
/**
 * Client bootstrap tests (#298): direct navigation / reload to protected routes
 * must resolve the auth guard before vite-ssg mounts the app.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { defineComponent, h, type App } from 'vue'
import { RouterView } from 'vue-router'

vi.mock('@/App.vue', () => ({ default: defineComponent({ render: () => h(RouterView) }) }))

// What a missing chunk looks like per browser
const staleChunkErrors: Record<string, string> = vi.hoisted(() => ({
  chrome: 'Failed to fetch dynamically imported module: http://x/assets/a.js',
  firefox: 'error loading dynamically imported module: http://x/assets/a.js',
  safari: 'Importing a module script failed.',
  css: 'Unable to preload CSS for /assets/a.css',
  other: 'Cannot read properties of undefined'
}))

vi.mock('@/router', async importOriginal => {
  const { safeRedirectPath } = await importOriginal<typeof import('@/router')>()
  const page = (text: string) => defineComponent({ render: () => h('p', text) })
  return {
    safeRedirectPath,
    routes: [
      { path: '/', component: page('home') },
      { path: '/login', component: page('login') },
      {
        path: '/admin',
        component: page('admin'),
        meta: { requiresAuth: true, requiresAdmin: true }
      },
      {
        path: '/reviews',
        component: page('reviews'),
        meta: { requiresAuth: true, requiresReviewer: true }
      },
      ...Object.entries(staleChunkErrors).map(([kind, message]) => ({
        path: `/stale/${kind}`,
        component: () => Promise.reject(new Error(message))
      }))
    ]
  }
})

vi.mock('@/api/auth', () => ({
  refreshToken: vi.fn(),
  getCurrentUser: vi.fn(),
  logout: vi.fn()
}))

import * as authApi from '@/api/auth'

const admin = { id: 1, username: 'admin', email: 'a@example.org', role: 'admin' }

async function bootAt(path: string) {
  vi.resetModules()
  document.body.innerHTML = '<div id="app"></div>'
  window.history.replaceState(null, '', path)
  await import('@/main')
  await vi.waitFor(() => expect(document.querySelector('#app p')).not.toBeNull(), {
    timeout: 2000
  })
  return { text: document.querySelector('#app p')!.textContent, path: window.location.pathname }
}

// The first test pays the cold import of main.ts, which exceeds 5 s on a loaded runner
describe('client bootstrap auth guard', { timeout: 30000 }, () => {
  beforeEach(() => {
    localStorage.clear()
    vi.mocked(authApi.refreshToken).mockReset()
    vi.mocked(authApi.getCurrentUser).mockReset()
  })

  it('mounts a public route', async () => {
    expect(await bootAt('/')).toEqual({ text: 'home', path: '/' })
  })

  it('redirects an anonymous direct navigation to /admin to login', async () => {
    const result = await bootAt('/admin')
    expect(result).toEqual({ text: 'login', path: '/login' })
    expect(authApi.refreshToken).not.toHaveBeenCalled()
  })

  it('renders /admin on reload for an authenticated admin session', async () => {
    localStorage.setItem('user', JSON.stringify(admin))
    vi.mocked(authApi.refreshToken).mockResolvedValue({ access_token: 'fresh' } as never)
    vi.mocked(authApi.getCurrentUser).mockResolvedValue(admin as never)
    const result = await bootAt('/admin')
    expect(result).toEqual({ text: 'admin', path: '/admin' })
    expect(authApi.refreshToken).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['curator', '/reviews'],
    ['viewer', '/']
  ])('opens My reviews for a %s at %s', async (role, path) => {
    localStorage.setItem('user', JSON.stringify({ ...admin, role }))
    vi.mocked(authApi.refreshToken).mockResolvedValue({ access_token: 'fresh' } as never)
    vi.mocked(authApi.getCurrentUser).mockResolvedValue({ ...admin, role } as never)
    expect((await bootAt('/reviews')).path).toBe(path)
  })

  it('redirects to login when the stored session can no longer be refreshed', async () => {
    localStorage.setItem('user', JSON.stringify(admin))
    vi.mocked(authApi.refreshToken).mockRejectedValue({ response: { status: 401 } })
    const result = await bootAt('/admin')
    expect(result).toEqual({ text: 'login', path: '/login' })
  })
})

// The reload itself is not observable in jsdom, but each one is recorded in sessionStorage
describe('stale chunk recovery', { timeout: 30000 }, () => {
  beforeEach(() => {
    localStorage.clear()
    window.sessionStorage.clear()
  })

  async function openStalePage(kind: string) {
    await bootAt('/')
    const root = document.querySelector('#app') as unknown as { __vue_app__: App }
    const router = root.__vue_app__.config.globalProperties.$router
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {})
    await router.push(`/stale/${kind}`).catch(() => {})
    errors.mockRestore()
    return window.sessionStorage.getItem('kgdb:chunk-reload')
  }

  it.each(['chrome', 'firefox', 'safari', 'css'])('reloads once for the %s error', async kind => {
    expect(await openStalePage(kind)).not.toBeNull()
  })

  it('does not reload for other navigation errors', async () => {
    expect(await openStalePage('other')).toBeNull()
  })
})
