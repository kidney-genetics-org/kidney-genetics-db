/**
 * Targeted regression tests for Group D frontend security & lifecycle fixes:
 * - safeRedirectPath & /profile requiresAuth & nginx.prod.conf cache/timeouts
 * - Single-flight 401 refresh + Pinia sync/deduplicated listeners/logout re-entrancy
 * - JSON-LD <script> XSS escaping & SSG generate-gene-pages escaping/validation
 * - Log URL & Error sanitization + console echo sanitization + CSV formula protection
 * - Login.vue open-redirect block & initReady wait
 * - O(n*m) wildcardMatcher ReDoS protection
 * - debounce flush(args) after cancel()
 * - curation isPublicUrl malformed-URL guard & genes.ts encodeURIComponent
 */

import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import axios, { AxiosError } from 'axios'
import type { InternalAxiosRequestConfig } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'

import { routes, safeRedirectPath } from '@/router'
import apiClient, { getClientAccessToken, setClientAccessToken } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { serializeJsonLd, getGeneSchema } from '@/composables/useJsonLd'
import { isSafeGeneSymbol, renderGenePageHtml } from '../../scripts/generate-gene-pages'
import { sanitizeForLogging, sanitizeUrl } from '@/utils/logSanitizer'
import { LogService } from '@/services/logService'
import { useLogStore } from '@/stores/logStore'
import { toCsv as shareToCsv } from '@/composables/useShareExport'
import { matchesWildcard, validatePattern } from '@/utils/wildcardMatcher'
import { debounce } from '@/utils/debounce'
import { isPublicUrl } from '@/api/curation'
import { geneApi } from '@/api/genes'
import Login from '@/views/Login.vue'
import { withTooltips } from '@/components/auth/__tests__/formTestUtils'

vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

vi.stubGlobal(
  'matchMedia',
  vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
)

describe('Group D: routing, redirects & nginx config', () => {
  it('safeRedirectPath allows single-slash relative paths and blocks open redirects', () => {
    expect(safeRedirectPath('/profile')).toBe('/profile')
    expect(safeRedirectPath('/admin/logs?level=ERROR&q=pkd1')).toBe(
      '/admin/logs?level=ERROR&q=pkd1'
    )
    expect(safeRedirectPath('//evil.com/phish')).toBe('/')
    expect(safeRedirectPath('/\\evil.com')).toBe('/')
    expect(safeRedirectPath('https://evil.com')).toBe('/')
    expect(safeRedirectPath('javascript:alert(1)')).toBe('/')
    expect(safeRedirectPath('')).toBe('/')
    expect(safeRedirectPath(null)).toBe('/')
    expect(safeRedirectPath(['/admin'])).toBe('/')
  })

  it('marks /profile route as requiresAuth: true', () => {
    const profileRoute = routes.find(r => r.path === '/profile')
    expect(profileRoute?.meta?.requiresAuth).toBe(true)
  })

  it('nginx.prod.conf uses Cache-Control "no-cache" on / and 180s API proxy timeouts', () => {
    const nginxConf = readFileSync(resolve(import.meta.dirname, '../../nginx.prod.conf'), 'utf-8')
    const rootLocation = nginxConf.match(/location \/ \{[\s\S]*?\n {4}\}/)?.[0] ?? ''
    expect(rootLocation).toContain('add_header Cache-Control "no-cache";')
    expect(rootLocation.match(/add_header Cache-Control/g)).toHaveLength(1)

    const apiLocation = nginxConf.match(/location \/api\/ \{[\s\S]*?\n {4}\}/)?.[0] ?? ''
    expect(apiLocation).toContain('proxy_read_timeout 180s;')
    expect(apiLocation).toContain('proxy_send_timeout 180s;')
  })
})

describe('Group D: single-flight 401 refresh & Pinia auth sync', () => {
  const originalAdapter = apiClient.defaults.adapter

  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.stubGlobal('logService', {
      debug: vi.fn(),
      info: vi.fn(),
      warn: vi.fn(),
      error: vi.fn(),
      critical: vi.fn()
    })
  })

  afterEach(() => {
    apiClient.defaults.adapter = originalAdapter
    vi.restoreAllMocks()
  })

  it('deduplicates concurrent 401 refreshes and updates Pinia store synchronously', async () => {
    const store = useAuthStore()
    store.accessToken = 'expired-token'
    // flush: 'sync' propagates immediately without waiting for a microtask
    expect(getClientAccessToken()).toBe('expired-token')

    apiClient.defaults.adapter = async (cfg: InternalAxiosRequestConfig) => {
      const respond = (status: number, data: unknown) => ({
        data,
        status,
        statusText: String(status),
        headers: {},
        config: cfg
      })
      if (cfg.headers.Authorization !== 'Bearer fresh-token') {
        throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', cfg, null, respond(401, {}))
      }
      return respond(200, { ok: true, url: cfg.url })
    }

    let resolveRefresh!: (_value: { data: { access_token: string } }) => void
    const refreshSpy = vi.spyOn(axios, 'post').mockImplementation(
      () =>
        new Promise(resolve => {
          resolveRefresh = resolve
        }) as never
    )

    const p1 = apiClient.get('/api/protected-1')
    const p2 = apiClient.get('/api/protected-2')

    await flushPromises()
    expect(refreshSpy).toHaveBeenCalledTimes(1)

    resolveRefresh({ data: { access_token: 'fresh-token' } })
    const [r1, r2] = await Promise.all([p1, p2])

    expect(r1.data).toEqual({ ok: true, url: '/api/protected-1' })
    expect(r2.data).toEqual({ ok: true, url: '/api/protected-2' })
    expect(refreshSpy).toHaveBeenCalledTimes(1)
    expect(getClientAccessToken()).toBe('fresh-token')
    expect(store.accessToken).toBe('fresh-token')
  })

  it('dispatches auth:logout only once when concurrent 401 refresh fails', async () => {
    setClientAccessToken('expired-token')
    localStorage.setItem('user', JSON.stringify({ id: 1, username: 'u' }))

    apiClient.defaults.adapter = async (cfg: InternalAxiosRequestConfig) => {
      throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', cfg, null, {
        data: {},
        status: 401,
        statusText: '401',
        headers: {},
        config: cfg
      })
    }

    vi.spyOn(axios, 'post').mockRejectedValue({ response: { status: 401 } })

    const logoutEvents = vi.fn()
    window.addEventListener('auth:logout', logoutEvents)
    try {
      const results = await Promise.allSettled([
        apiClient.get('/api/fail-1'),
        apiClient.get('/api/fail-2')
      ])
      expect(results.every(r => r.status === 'rejected')).toBe(true)
      expect(logoutEvents).toHaveBeenCalledTimes(1)
      expect(getClientAccessToken()).toBeNull()
      expect(localStorage.getItem('user')).toBeNull()
    } finally {
      window.removeEventListener('auth:logout', logoutEvents)
    }
  })

  it('skips server logout when accessToken is null and guards logout re-entrancy', async () => {
    const realLocation = window.location
    vi.stubGlobal('location', { href: '/admin' })

    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} } as never)

    try {
      const store = useAuthStore()
      // No access token -> should skip POST /api/auth/logout
      await store.logout('/login')
      expect(postSpy).not.toHaveBeenCalled()
      expect(window.location.href).toBe('/login')

      // Re-entrancy guard when logout is in flight
      let resolveServerLogout!: () => void
      postSpy.mockImplementation(
        () =>
          new Promise(resolve => {
            resolveServerLogout = () => resolve({ data: {} } as never)
          }) as never
      )
      store.accessToken = 'valid-token'
      const first = store.logout('/a')
      const second = store.logout('/b')
      expect(postSpy).toHaveBeenCalledTimes(1)
      resolveServerLogout()
      await Promise.all([first, second])
      expect(window.location.href).toBe('/a')
    } finally {
      vi.stubGlobal('location', realLocation)
    }
  })
})

describe('Group D: JSON-LD XSS escaping & SSG gene pages', () => {
  it('escapes HTML-breaking characters and line separators in serializeJsonLd', () => {
    const payload = {
      name: '</script><script>alert(1)</script>&\u2028\u2029'
    }
    const serialized = serializeJsonLd(payload)
    expect(serialized).not.toContain('</script>')
    expect(serialized).not.toContain('<')
    expect(serialized).not.toContain('>')
    expect(serialized).not.toContain('&')
    expect(serialized).not.toContain('\u2028')
    expect(serialized).not.toContain('\u2029')
    expect(JSON.parse(serialized)).toEqual(payload)
  })

  it('encodes approved_symbol in getGeneSchema @id and url', () => {
    const schema = getGeneSchema({ approved_symbol: 'A/B?C#D' })
    expect(schema['@id']).toContain('/genes/A%2FB%3FC%23D')
    expect(schema.url).toContain('/genes/A%2FB%3FC%23D')
  })

  it('renderGenePageHtml safely escapes script breakout and $& replacer sequences', () => {
    const template = '<!doctype html><html><head><title>KGDB</title></head><body></body></html>'
    const html = renderGenePageHtml(template, {
      approved_symbol: 'PKD1',
      approved_name: 'polycystin $& $` </script><img src=x>',
      evidence_score: 91.5
    })

    expect(html).toContain('polycystin $&amp; $` &lt;/script&gt;&lt;img src=x&gt;')
    // No unescaped </script> inside the JSON-LD payload (only the single closing tag for the ld+json script)
    expect(html.match(/<\/script>/g)).toHaveLength(1)
    expect(html).toContain('\\u003c/script\\u003e')
    expect(html).not.toContain('</head></head>')
  })

  it('isSafeGeneSymbol validates gene symbols before filesystem writes', () => {
    expect(isSafeGeneSymbol('PKD1')).toBe(true)
    expect(isSafeGeneSymbol('HLA-DRB1')).toBe(true)
    expect(isSafeGeneSymbol('C1orf1')).toBe(true)
    expect(isSafeGeneSymbol('../evil')).toBe(false)
    expect(isSafeGeneSymbol('PKD1/../../x')).toBe(false)
    expect(isSafeGeneSymbol('PKD1\\x')).toBe(false)
    expect(isSafeGeneSymbol('.hidden')).toBe(false)
    expect(isSafeGeneSymbol('')).toBe(false)
  })
})

describe('Group D: log sanitization & CSV formula injection', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('sanitizeUrl redacts sensitive query params while keeping benign ones', () => {
    expect(
      sanitizeUrl('https://kidney-genetics.org/reset-password?token=secret123&next=/login')
    ).toBe('https://kidney-genetics.org/reset-password?token=REDACTED&next=%2Flogin')

    expect(sanitizeUrl('/reset-password?reset_token=abc&api_key=xyz&secret=1&password=pw')).toBe(
      '/reset-password?reset_token=REDACTED&api_key=REDACTED&secret=REDACTED&password=REDACTED'
    )

    expect(sanitizeUrl('https://kidney-genetics.org/genes?search=PKD1')).toBe(
      'https://kidney-genetics.org/genes?search=PKD1'
    )
    expect(sanitizeUrl('https://kidney-genetics.org/login?reason=password_changed')).toBe(
      'https://kidney-genetics.org/login?reason=password_changed'
    )
  })

  it('sanitizeForLogging preserves Error details and redacts sensitive content inside them', () => {
    const err = new TypeError('Failed for user alice@example.com')
    const sanitized = sanitizeForLogging(err) as Record<string, unknown>
    expect(sanitized.name).toBe('TypeError')
    expect(sanitized.message).toBe('Failed for user [REDACTED_EMAIL]')
    expect(typeof sanitized.stack).toBe('string')
  })

  it('LogService sanitizes URLs and consoleEcho output', async () => {
    const realHref = window.location.href
    window.history.replaceState(null, '', '/reset-password?token=super-secret-reset')
    const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})

    try {
      const store = useLogStore()
      const service = new LogService()
      service.store = store
      service.consoleEcho = true

      service.error('Contact alice@example.com', { password: 'my-secret-password' })
      await flushPromises()

      expect(consoleSpy).toHaveBeenCalledWith('[ERROR]', 'Contact [REDACTED_EMAIL]', {
        password: '[REDACTED_SENSITIVE]'
      })
      expect(store.logs[0]?.url).toContain('token=REDACTED')
      expect(store.logs[0]?.url).not.toContain('super-secret-reset')

      const exported = service.exportLogs()
      expect(String(exported.url)).toContain('token=REDACTED')
      expect(String(exported.url)).not.toContain('super-secret-reset')

      const storeExport = JSON.parse(store.exportLogs({ format: 'json' }) as string) as {
        metadata: { url: string }
      }
      expect(storeExport.metadata.url).toContain('token=REDACTED')
      expect(storeExport.metadata.url).not.toContain('super-secret-reset')
    } finally {
      consoleSpy.mockRestore()
      window.history.replaceState(null, '', realHref)
    }
  })

  it('neutralizes CSV formula injection in both logStore and useShareExport', async () => {
    const store = useLogStore()
    store.addLogEntry({
      timestamp: '2026-01-01T00:00:00Z',
      level: 'INFO',
      message: '=CMD("calc")',
      data: null,
      correlationId: '+1+1',
      url: '@SUM(A1:A2)'
    })
    await flushPromises()

    const logCsv = store.exportLogs({ format: 'csv' }) as string
    expect(logCsv).toContain("'=CMD")
    expect(logCsv).toContain("'+1+1")
    expect(logCsv).toContain("'@SUM(A1:A2)")

    const sharedCsv = shareToCsv([
      ['Gene', 'Score', 'Note'],
      ['PKD1', -0.5, '=HYPERLINK("http://evil")'],
      ['PKD2', 10, '+cmd'],
      ['NPHS1', 5, '-1+2'],
      ['WT1', 3, '@evil']
    ])
    expect(sharedCsv).toContain(`PKD1,-0.5,"'=HYPERLINK(""http://evil"")"`)
    expect(sharedCsv).toContain("PKD2,10,'+cmd")
    expect(sharedCsv).toContain("NPHS1,5,'-1+2")
    expect(sharedCsv).toContain("WT1,3,'@evil")
  })
})

describe('Group D: Login.vue redirect safety & initReady', () => {
  it('blocks open redirect on login and redirects authenticated users after initReady', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const authStore = useAuthStore()

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { render: () => null } },
        { path: '/login', component: Login },
        { path: '/admin', component: { render: () => null } },
        { path: '/:rest(.*)', component: { render: () => null } }
      ]
    })

    // Start on /login?redirect=//evil.com while already authenticated once initialize() finishes
    await router.push('/login?redirect=//evil.com')
    authStore.user = {
      id: 1,
      email: 'a@example.org',
      username: 'admin',
      role: 'admin',
      is_active: true,
      created_at: '2024-01-01T00:00:00Z',
      updated_at: '2024-01-01T00:00:00Z'
    }
    authStore.accessToken = 'tok'

    const replaceSpy = vi.spyOn(router, 'replace')
    const wrapper = mount(withTooltips(Login), {
      global: { plugins: [router, pinia] }
    })

    // Not redirected yet while initReady is pending
    await flushPromises()
    expect(replaceSpy).not.toHaveBeenCalled()

    // Resolve initReady via initialize() (no localStorage user -> returns immediately & resolves initReady)
    await authStore.initialize()
    await flushPromises()

    expect(replaceSpy).toHaveBeenCalledWith('/')
    wrapper.unmount()
  })
})

describe('Group D: wildcardMatcher, debounce, curation & genes API', () => {
  it('matchesWildcard handles wildcards, regex metacharacters, and ReDoS inputs fast', () => {
    expect(matchesWildcard('COL4A1', 'col*')).toBe(true)
    expect(matchesWildcard('PKD1', 'PKD?')).toBe(true)
    expect(matchesWildcard('PKD10', 'PKD?')).toBe(false)
    expect(matchesWildcard('A.B+C(1)', 'a.b+c(1)')).toBe(true)
    expect(matchesWildcard('AXB+C(1)', 'a.b+c(1)')).toBe(false)
    expect(validatePattern('***').isValid).toBe(false)

    // Pathological ReDoS pattern completes in linear/polynomial time
    const start = window.performance.now()
    expect(matchesWildcard(`${'a'.repeat(60)}!`, `${'*a'.repeat(20)}*b`)).toBe(false)
    expect(window.performance.now() - start).toBeLessThan(50)
  })

  it('debounce flush(args) executes immediately even after cancel()', () => {
    vi.useFakeTimers()
    const fn = vi.fn()
    const debounced = debounce(fn, 500)

    debounced('queued')
    debounced.cancel()
    debounced.flush('immediate')

    expect(fn).toHaveBeenCalledTimes(1)
    expect(fn).toHaveBeenCalledWith('immediate')

    // flush() with no args uses pending lastArgs
    debounced('pending')
    debounced.flush()
    expect(fn).toHaveBeenCalledTimes(2)
    expect(fn).toHaveBeenLastCalledWith('pending')

    // Timer was cleared so advancing timers does not fire again
    vi.advanceTimersByTime(1000)
    expect(fn).toHaveBeenCalledTimes(2)
    vi.useRealTimers()
  })

  it('isPublicUrl returns false on malformed URLs instead of throwing', () => {
    expect(isPublicUrl('https://[invalid')).toBe(false)
    expect(isPublicUrl('https://example.org/path')).toBe(true)
    expect(isPublicUrl('https://localhost/path')).toBe(false)
  })

  it('geneApi.getGene and getGeneEvidence URL-encode symbol path segments', async () => {
    const getSpy = vi.spyOn(apiClient, 'get')
    getSpy.mockResolvedValueOnce({
      data: { data: { id: 1, type: 'gene', attributes: { approved_symbol: 'A/B' } } }
    } as never)
    getSpy.mockResolvedValueOnce({
      data: { data: [], meta: {} }
    } as never)

    await geneApi.getGene('A/B?x=1')
    await geneApi.getGeneEvidence('A/B#frag')

    expect(getSpy).toHaveBeenNthCalledWith(1, '/api/genes/A%2FB%3Fx%3D1')
    expect(getSpy).toHaveBeenNthCalledWith(2, '/api/genes/A%2FB%23frag/evidence')
    getSpy.mockRestore()
  })
})
