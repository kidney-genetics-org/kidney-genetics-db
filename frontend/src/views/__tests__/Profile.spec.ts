/**
 * An invalid change-password submit focuses the offending field and links it to the error (#327).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import Profile from '@/views/Profile.vue'
import { useAuthStore } from '@/stores/auth'
import type { User } from '@/types/auth'
import { expectLinkedError, field, withTooltips } from '@/components/auth/__tests__/formTestUtils'

vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/api/auth', () => ({
  changePassword: vi.fn(),
  updateProfile: vi.fn(),
  getLinkedIdentities: vi.fn().mockResolvedValue([]),
  getOAuthProviders: vi.fn().mockResolvedValue([]),
  unlinkIdentity: vi.fn()
}))
import { toast } from 'vue-sonner'
import * as authApi from '@/api/auth'
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

let wrapper: VueWrapper | undefined
beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(authApi.getLinkedIdentities).mockResolvedValue([])
  vi.mocked(authApi.getOAuthProviders).mockResolvedValue([])
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
})

async function mountProfile(user?: Partial<User>) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const authStore = useAuthStore()
  if (user) {
    authStore.accessToken = 'test-token'
    authStore.user = {
      id: 1,
      username: 'reviewer1',
      email: 'reviewer1@example.org',
      full_name: 'Dr. Reviewer',
      orcid: null,
      affiliation: null,
      display_consent: false,
      role: 'reviewer',
      is_active: true,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
      ...user
    }
  }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:rest(.*)', component: { render: () => null } }]
  })
  wrapper = mount(withTooltips(Profile), {
    global: {
      plugins: [router, pinia],
      stubs: { NotificationPrefsCard: true }
    },
    attachTo: document.body
  })
  await flushPromises()
  return { wrapper, authStore }
}

async function submit(current = '', next = '', confirm = '') {
  const { wrapper: w } = await mountProfile()
  await w.find('input[name="currentPassword"]').setValue(current)
  await w.find('input[name="newPassword"]').setValue(next)
  await w.find('input[name="confirmPassword"]').setValue(confirm)
  const form = w.get('form[data-testid="change-password-form"]')
  ;(form.find('button[type="submit"]').element as HTMLElement).focus()
  await form.trigger('submit')
  // vee-validate validates asynchronously before calling the submit handler
  await new Promise(resolve => setTimeout(resolve, 10))
  await flushPromises()
  return w
}

describe('Profile change password', () => {
  it.each([
    ['', '', '', 'currentPassword'],
    ['old', '', '', 'newPassword'],
    ['old', 'Str0ng!pass', 'other', 'confirmPassword'],
    ['old', 'short', 'short', 'newPassword']
  ])('focuses and links the invalid field for %j/%j/%j (#327)', async (c, n, f, name) => {
    const w = await submit(c, n, f)
    expect(document.activeElement?.getAttribute('name')).toBe(name)
    expectLinkedError(w.element, name)
    if (c) expect(field(w.element, 'currentPassword').getAttribute('aria-invalid')).toBe('false')
    expect(authApi.changePassword).not.toHaveBeenCalled()
  })

  it('shows account data as text, not disabled inputs', async () => {
    const w = await submit()
    expect(w.findAll('input[disabled]').length).toBe(0)
    expect(w.find('dl').exists()).toBe(true)
  })
})

describe('Profile reviewer profile form', () => {
  it('saves ORCID iD and affiliation via updateProfile and updates authStore.user', async () => {
    const { wrapper: w, authStore } = await mountProfile({
      orcid: null,
      affiliation: null
    })
    const updatedUser: User = {
      ...authStore.user!,
      orcid: '0000-0002-1825-0097',
      affiliation: 'Charité – Universitätsmedizin Berlin'
    }
    vi.mocked(authApi.updateProfile).mockResolvedValueOnce(updatedUser)

    const orcidInput = w.get('#profile-orcid')
    const affiliationInput = w.get('#profile-affiliation')
    expect(orcidInput.attributes('placeholder')).toBe('0000-0002-1825-0097')
    expect(affiliationInput.attributes('placeholder')).toBe('Charité – Universitätsmedizin Berlin')
    expect(w.text()).toContain('16-digit ORCID iD with hyphens, e.g. 0000-0002-1825-0097')

    await orcidInput.setValue('0000-0002-1825-0097')
    await affiliationInput.setValue('Charité – Universitätsmedizin Berlin')
    await w.get('form[data-testid="reviewer-profile-form"]').trigger('submit')
    await flushPromises()

    expect(authApi.updateProfile).toHaveBeenCalledWith({
      orcid: '0000-0002-1825-0097',
      affiliation: 'Charité – Universitätsmedizin Berlin'
    })
    expect(authStore.user?.orcid).toBe('0000-0002-1825-0097')
    expect(authStore.user?.affiliation).toBe('Charité – Universitätsmedizin Berlin')
    expect(w.find('a[href="https://orcid.org/0000-0002-1825-0097"]').exists()).toBe(true)
    expect(toast.success).toHaveBeenCalledWith('Reviewer profile saved.')
  })

  it('shows inline validation error alert when backend rejects an invalid ORCID checksum', async () => {
    const { wrapper: w } = await mountProfile()
    vi.mocked(authApi.updateProfile).mockRejectedValueOnce({
      response: {
        status: 400,
        data: { detail: 'ORCID check digit is invalid' }
      }
    })

    await w.get('#profile-orcid').setValue('0000-0002-1825-0099')
    await w.get('form[data-testid="reviewer-profile-form"]').trigger('submit')
    await flushPromises()

    const alert = w.get('form[data-testid="reviewer-profile-form"] [role="alert"]')
    expect(alert.text()).toContain('ORCID check digit is invalid')
    expect(toast.success).not.toHaveBeenCalled()
  })
})
