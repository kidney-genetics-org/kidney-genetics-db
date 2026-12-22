import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import Login from '@/views/Login.vue'
import Profile from '@/views/Profile.vue'
import { useAuthStore } from '@/stores/auth'
import { withTooltips } from '@/components/auth/__tests__/formTestUtils'
import type { LinkedIdentity, OAuthProviderInfo } from '@/api/auth'

vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/api/auth', () => ({
  login: vi.fn(),
  getCurrentUser: vi.fn(),
  updateProfile: vi.fn(),
  changePassword: vi.fn(),
  getOAuthProviders: vi.fn(),
  exchangeOAuthCode: vi.fn(),
  getLinkedIdentities: vi.fn(),
  startGeneCuratorLink: vi.fn(),
  unlinkIdentity: vi.fn()
}))

import * as authApi from '@/api/auth'

vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'matchMedia',
  vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
)

const GC_PROVIDER: OAuthProviderInfo = {
  id: 'gene_curator',
  name: 'Gene Curator',
  authorize_url: '/api/auth/oauth/gene-curator/start'
}

const GC_IDENTITY: LinkedIdentity = {
  provider: 'gene_curator',
  subject: 'gc-user-99123456789',
  email: 'curator@example.org',
  linked_at: '2026-11-15T12:00:00Z',
  external_metadata: { name: 'Dr. Curator' }
}

let wrapper: VueWrapper | undefined

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(authApi.getOAuthProviders).mockResolvedValue([])
  vi.mocked(authApi.getLinkedIdentities).mockResolvedValue([])
  vi.mocked(authApi.unlinkIdentity).mockResolvedValue(undefined)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
})

async function mountLogin(path: string, pinia = createPinia()) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', component: Login },
      { path: '/reviews', component: { render: () => null } },
      { path: '/:rest(.*)', component: { render: () => null } }
    ]
  })
  await router.push(path)
  await router.isReady()
  wrapper = mount(withTooltips(Login), {
    global: { plugins: [router, pinia] }
  })
  await flushPromises()
  return { wrapper, router }
}

async function mountProfile(path = '/profile', accessToken: string | null = 'jwt-test-token') {
  const pinia = createPinia()
  setActivePinia(pinia)
  const authStore = useAuthStore()
  authStore.accessToken = accessToken
  authStore.user = {
    id: 7,
    username: 'reviewer1',
    email: 'reviewer1@example.org',
    role: 'reviewer',
    is_active: true,
    created_at: '2026-01-10T00:00:00Z'
  } as never

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/profile', component: Profile },
      { path: '/:rest(.*)', component: { render: () => null } }
    ]
  })
  await router.push(path)
  await router.isReady()
  wrapper = mount(withTooltips(Profile), {
    global: {
      plugins: [router, pinia],
      stubs: { NotificationPrefsCard: true }
    }
  })
  await flushPromises()
  return { wrapper, router, authStore }
}

describe('Login federated OAuth SSO', () => {
  it('renders Sign in with Gene Curator only when getOAuthProviders returns it', async () => {
    vi.mocked(authApi.getOAuthProviders).mockResolvedValueOnce([GC_PROVIDER])
    const { wrapper: w } = await mountLogin('/login?redirect=/reviews')

    expect(w.text()).toContain('Or continue with')
    const link = w.find('a[href="/api/auth/oauth/gene-curator/start?next=%2Freviews"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toContain('Sign in with Gene Curator')
  })

  it('hides SSO button and divider when getOAuthProviders returns empty', async () => {
    vi.mocked(authApi.getOAuthProviders).mockResolvedValueOnce([])
    const { wrapper: w } = await mountLogin('/login')

    expect(w.text()).not.toContain('Or continue with')
    expect(w.text()).not.toContain('Sign in with Gene Curator')
  })

  it('exchanges ?oauth_code via authStore.completeOAuthLogin and redirects to safe next', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const authStore = useAuthStore()
    const completeSpy = vi.spyOn(authStore, 'completeOAuthLogin').mockResolvedValueOnce(true)

    const { router } = await mountLogin('/login?oauth_code=handoff-token-123&next=/reviews', pinia)

    expect(completeSpy).toHaveBeenCalledWith('handoff-token-123')
    expect(router.currentRoute.value.path).toBe('/reviews')
  })

  it('shows ?oauth_error in alert banner and cleans the query parameter', async () => {
    const { wrapper: w, router } = await mountLogin(
      '/login?oauth_error=Sign-in%20session%20expired'
    )

    expect(w.find('[role="alert"]').text()).toBe('Sign-in session expired')
    expect(router.currentRoute.value.query.oauth_error).toBeUndefined()
  })
})

describe('Profile connected accounts', () => {
  it('renders linked Gene Curator identity and supports unlinking', async () => {
    vi.mocked(authApi.getLinkedIdentities)
      .mockResolvedValueOnce([GC_IDENTITY])
      .mockResolvedValueOnce([])
    vi.mocked(authApi.getOAuthProviders).mockResolvedValue([GC_PROVIDER])

    const { wrapper: w } = await mountProfile('/profile')

    expect(w.text()).toContain('Connected accounts')
    expect(w.text()).toContain('Connected')
    expect(w.text()).toContain('curator@example.org')
    expect(w.text()).toContain('gc-user-99123456789')

    const unlinkBtn = w.findAll('button').find(b => b.text().trim() === 'Unlink')
    expect(unlinkBtn).toBeDefined()
    await unlinkBtn!.trigger('click')
    await flushPromises()

    expect(authApi.unlinkIdentity).toHaveBeenCalledWith('gene_curator')
    expect(w.text()).toContain('Link Gene Curator account')
  })

  describe('linking', () => {
    const realLocation = window.location
    const assign = vi.fn()

    beforeEach(() => {
      vi.stubGlobal('location', { ...realLocation, assign })
      vi.mocked(authApi.getOAuthProviders).mockResolvedValue([GC_PROVIDER])
    })
    afterEach(() => {
      vi.stubGlobal('location', realLocation)
    })

    const linkButton = (w: VueWrapper) =>
      w.findAll('button').find(b => b.text() === 'Link Gene Curator account')!

    it('opens the authorization page without putting the access token in a URL', async () => {
      vi.mocked(authApi.startGeneCuratorLink).mockResolvedValue('https://gc.example/authorize?s=1')
      const { wrapper: w } = await mountProfile('/profile', 'my-access-token')
      expect(w.html()).not.toContain('my-access-token')

      await linkButton(w).trigger('click')
      await flushPromises()

      expect(authApi.startGeneCuratorLink).toHaveBeenCalledWith('/profile')
      expect(assign).toHaveBeenCalledWith('https://gc.example/authorize?s=1')
      expect(linkButton(w).attributes('disabled')).toBeUndefined()
    })

    it('shows why linking could not start and allows another try', async () => {
      vi.mocked(authApi.startGeneCuratorLink).mockRejectedValue({
        response: { status: 503, data: { error: { detail: 'Gene Curator is not configured' } } }
      })
      const { wrapper: w } = await mountProfile('/profile')

      await linkButton(w).trigger('click')
      await flushPromises()

      expect(assign).not.toHaveBeenCalled()
      expect(w.get('[role="alert"]').text()).toBe('Gene Curator is not configured')
      expect(linkButton(w).attributes('disabled')).toBeUndefined()
    })
  })

  it('shows inline confirmation banner for ?oauth_linked=gene_curator and cleans query param', async () => {
    vi.mocked(authApi.getLinkedIdentities).mockResolvedValueOnce([GC_IDENTITY])
    vi.mocked(authApi.getOAuthProviders).mockResolvedValueOnce([GC_PROVIDER])

    const { wrapper: w, router } = await mountProfile('/profile?oauth_linked=gene_curator')

    expect(w.find('[role="status"]').text()).toContain('Gene Curator account linked successfully.')
    expect(router.currentRoute.value.query.oauth_linked).toBeUndefined()
  })

  it('shows muted note when OAuth federation is not configured', async () => {
    vi.mocked(authApi.getLinkedIdentities).mockResolvedValueOnce([])
    vi.mocked(authApi.getOAuthProviders).mockResolvedValueOnce([])

    const { wrapper: w } = await mountProfile('/profile')

    expect(w.text()).toContain('An administrator can connect your account to Gene Curator')
    expect(w.text()).not.toContain('Link Gene Curator account')
  })
})
