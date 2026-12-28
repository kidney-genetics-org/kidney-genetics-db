/**
 * If the login dialog cannot be loaded, the Login button must still lead to a sign-in form (#664).
 */
import { expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { h } from 'vue'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import AppHeader from '@/layouts/AppHeader.vue'
import { TooltipProvider } from '@/components/ui/tooltip'

vi.mock('@/components/auth/LoginModal.vue', () => {
  throw new TypeError('Failed to fetch dynamically imported module')
})
vi.stubGlobal(
  'matchMedia',
  vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
)

it('opens the sign-in page when the dialog does not load', async () => {
  const assign = vi.fn()
  vi.stubGlobal('location', { ...window.location, assign })
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:path(.*)*', component: { render: () => null } }]
  })
  await router.push('/')
  const wrapper = mount(() => h(TooltipProvider, () => h(AppHeader)), {
    global: { plugins: [router, createPinia()], config: { errorHandler: () => {} } }
  })
  await wrapper.get('[data-auth-login]').trigger('click')
  await flushPromises()
  await vi.waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith('/login'))
  wrapper.unmount()
})
