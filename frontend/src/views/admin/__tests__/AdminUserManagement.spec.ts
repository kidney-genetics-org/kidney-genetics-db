/**
 * The real user-form checkboxes must reach the submitted payload (#299).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { h } from 'vue'
import { toast } from 'vue-sonner'
import { TooltipProvider } from '@/components/ui/tooltip'
import AdminUserManagement from '@/views/admin/AdminUserManagement.vue'

const user = {
  id: 3,
  username: 'curator1',
  email: 'curator1@example.org',
  full_name: '',
  role: 'curator',
  is_active: true,
  is_verified: false
}
const self = { ...user, id: 1, username: 'admin', role: 'admin' }
const store = {
  user: { id: 1 },
  getAllUsers: vi.fn(async () => [user, self]),
  deleteUser: vi.fn(async () => {}),
  logout: vi.fn(async () => {}),
  updateUser: vi.fn(async (_id: number, updates: object) => ({ ...user, ...updates }))
}
vi.mock('@/stores/auth', () => ({ useAuthStore: () => store }))
const provisionGeneCurator = vi.hoisted(() => vi.fn())
vi.mock('@/api/reviews', async original => ({
  ...(await original<object>()),
  reviewsApi: { provisionGeneCurator }
}))
const resendInvite = vi.hoisted(() => vi.fn())
vi.mock('@/api/auth', async original => ({ ...(await original<object>()), resendInvite }))
vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
)
vi.stubGlobal(
  'matchMedia',
  vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
)

describe('AdminUserManagement user form', () => {
  it('sends the toggled Active and Email Verified values on update', async () => {
    const wrapper = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()
    ;(document.querySelector('table button[aria-label^="Edit"]') as HTMLElement).click() // edit
    await flushPromises()

    const active = document.getElementById('is_active')!
    expect(active.getAttribute('aria-checked')).toBe('true')
    active.click()
    document.getElementById('is_verified')!.click()
    await flushPromises()
    ;[...document.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Update')!.click()
    await flushPromises()

    expect(store.updateUser).toHaveBeenCalledWith(
      3,
      expect.objectContaining({ is_active: false, is_verified: true })
    )
    wrapper.unmount()
  })
})

describe('AdminUserManagement status toggle (#317)', () => {
  let wrapper: ReturnType<typeof mount> | undefined
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => {
    wrapper?.unmount()
    document.body.innerHTML = ''
  })

  async function mountView() {
    wrapper = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()
  }
  // Row action buttons: [edit, toggle status, delete]
  const rowButtons = (username: string) =>
    [
      ...[...document.querySelectorAll('tbody tr')]
        .find(r => r.textContent?.includes(username))!
        .querySelectorAll('button')
    ] as HTMLElement[]
  const button = (text: string) =>
    [...document.querySelectorAll('button')].find(b => b.textContent?.trim() === text)!

  it('disables the status toggle, Active checkbox and role select on your own row', async () => {
    await mountView()
    expect(rowButtons('admin')[1].hasAttribute('disabled')).toBe(true)
    expect(rowButtons('curator1')[1].hasAttribute('disabled')).toBe(false)

    rowButtons('admin')[0].click() // edit own account
    await flushPromises()
    expect(document.getElementById('is_active')!.hasAttribute('disabled')).toBe(true)
    expect(document.getElementById('role')!.hasAttribute('disabled')).toBe(true)
  })

  it('keeps the role select enabled when editing another user', async () => {
    await mountView()
    rowButtons('curator1')[0].click()
    await flushPromises()
    expect(document.getElementById('role')!.hasAttribute('disabled')).toBe(false)
  })

  it('names every role an account can have', async () => {
    store.getAllUsers.mockResolvedValueOnce([{ ...user, role: 'reviewer' }, self])
    await mountView()
    rowButtons('curator1')[0].click()
    await flushPromises()
    expect(document.getElementById('role')!.textContent).toContain('reviewer')
  })

  it('asks before deactivating another user; Cancel does nothing', async () => {
    await mountView()
    rowButtons('curator1')[1].click()
    await flushPromises()
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain('curator1')

    button('Cancel').click()
    await flushPromises()
    expect(store.updateUser).not.toHaveBeenCalled()
  })

  it('deactivates once on confirm', async () => {
    await mountView()
    rowButtons('curator1')[1].click()
    await flushPromises()
    button('Deactivate').click()
    await flushPromises()
    expect(store.updateUser).toHaveBeenCalledTimes(1)
    expect(store.updateUser).toHaveBeenCalledWith(3, { is_active: false })
  })

  it('says why the server refused the change', async () => {
    store.updateUser.mockRejectedValueOnce({
      response: { status: 409, data: { error: { detail: 'The last admin must stay active' } } },
      message: 'Request failed with status code 409'
    })
    await mountView()
    rowButtons('curator1')[1].click()
    await flushPromises()
    button('Deactivate').click()
    await flushPromises()
    expect(vi.mocked(toast.error).mock.calls[0]![0]).toBe(
      'Failed to update user status: The last admin must stay active'
    )
  })
})

describe('AdminUserManagement table', () => {
  afterEach(() => {
    wrapper?.unmount()
    document.body.innerHTML = ''
  })
  let wrapper: ReturnType<typeof mount> | undefined

  it('lists every user unpaginated in API order', async () => {
    const many = Array.from({ length: 12 }, (_, i) => ({
      ...user,
      id: 10 + i,
      username: `u${12 - i}`
    }))
    store.getAllUsers.mockResolvedValueOnce(many)
    wrapper = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()
    const names = [...document.querySelectorAll('tbody tr')].map(r => r.children[0].textContent)
    expect(names).toEqual(many.map(u => u.username))
  })
})

describe('AdminUserManagement answers that arrive late', () => {
  const other = { ...user, id: 4, username: 'curator2', email: 'curator2@example.org' }
  let wrapper: ReturnType<typeof mount> | undefined
  const click = async (label: string) => {
    const buttons = [...document.querySelectorAll('button')]
    buttons
      .findLast(b => b.textContent?.trim() === label || b.getAttribute('aria-label') === label)!
      .click()
    await flushPromises()
  }
  beforeEach(async () => {
    vi.clearAllMocks()
    store.getAllUsers.mockResolvedValueOnce([user, other])
    wrapper = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()
  })
  afterEach(() => {
    wrapper?.unmount()
    document.body.innerHTML = ''
  })
  const actions = (username: string) =>
    [...document.querySelectorAll('tbody tr')]
      .find(r => r.textContent?.includes(username))!
      .querySelectorAll('button')

  it('keeps the delete question open until the server agrees', async () => {
    let refuse!: (_e: object) => void
    store.deleteUser.mockReturnValueOnce(new Promise<void>((_, reject) => (refuse = reject)))
    ;[...actions('curator1')].at(-1)!.click()
    await flushPromises()
    await click('Delete')
    const dialog = () => document.querySelector('[role="alertdialog"]')
    const confirm = () => [...dialog()!.querySelectorAll('button')].at(-1)!
    expect(confirm().getAttribute('aria-disabled')).toBe('true')
    refuse({ response: { data: { detail: 'Has records' } } })
    await flushPromises()
    expect(confirm().hasAttribute('aria-disabled')).toBe(false)
    await click('Delete')
    expect(dialog()).toBeNull()
  })

  it('resends an invite after a confirmation and shows the link only without email', async () => {
    const invite = () =>
      [...actions('curator1')].find(b => b.getAttribute('aria-label')?.startsWith('Resend'))!
    resendInvite.mockResolvedValueOnce({ email: user.email, invite_url: null })
    invite().click()
    await flushPromises()
    expect(resendInvite).not.toHaveBeenCalled()
    await click('Send link')
    expect(resendInvite).toHaveBeenCalledExactlyOnceWith(user.id)
    expect(document.querySelector('[role="alertdialog"]')).toBeNull()

    resendInvite.mockResolvedValueOnce({ email: user.email, invite_url: 'https://x.test/t' })
    invite().click()
    await flushPromises()
    await click('Send link')
    expect(document.querySelector('[role="alertdialog"]')!.textContent).toContain(
      'https://x.test/t'
    )
  })

  it('offers no Gene Curator account for an inactive user', async () => {
    wrapper!.unmount()
    store.getAllUsers.mockResolvedValueOnce([{ ...user, is_active: false }, other])
    wrapper = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } },
      attachTo: document.body
    })
    await flushPromises()
    const assignButton = (username: string) =>
      [...actions(username)].find(b => b.getAttribute('aria-label')?.includes('Gene Curator'))!
    expect(assignButton('curator1').disabled).toBe(true)
    expect(assignButton('curator2').disabled).toBe(false)
  })

  it('removes the deleted user while the question about another one stays open', async () => {
    let deleted!: () => void
    store.deleteUser.mockReturnValueOnce(new Promise<void>(resolve => (deleted = resolve)))
    ;[...actions('curator1')].at(-1)!.click()
    await flushPromises()
    await click('Delete')
    ;[...actions('curator2')].at(-1)!.click()
    await flushPromises()
    deleted()
    await flushPromises()

    expect(toast.success).toHaveBeenCalledWith('User curator1 deleted', expect.anything())
    const table = document.querySelector('tbody')!.textContent
    expect(table).not.toContain('curator1')
    expect(table).toContain('curator2')
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain('curator2')
  })

  const assign = async (result: object) => {
    provisionGeneCurator.mockResolvedValueOnce({ setup_url: null, ...result })
    const open = [...actions('curator1')].find(b =>
      b.getAttribute('aria-label')?.includes('Gene Curator')
    )!
    open.click()
    await flushPromises()
    await click('Assign Gene Curator account')
    return document.querySelector('[data-testid="gc-user-provision-result"]')!
  }

  it('warns that an account still has to be linked', async () => {
    const detail = 'It is linked to another KGDB account.'
    const result = await assign({ status: 'link_required', detail })
    expect(result.getAttribute('role')).toBe('alert')
    expect(result.className).toContain('warning')
    expect(result.textContent).toContain('Action needed')
    expect(result.textContent).not.toContain('not linked yet')
    expect(result.textContent).toContain(detail)
    const footer = [...document.querySelectorAll('[role="dialog"] button')].map(b =>
      b.textContent?.trim()
    )
    expect(footer).not.toContain('Done')
  })

  it('keeps the set-password link of an answer that arrives after closing the dialog', async () => {
    let answer!: (_r: object) => void
    provisionGeneCurator.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    ;[...actions('curator1')]
      .find(b => b.getAttribute('aria-label')?.includes('Gene Curator'))!
      .click()
    await flushPromises()
    await click('Assign Gene Curator account')
    await click('Cancel')
    answer({ status: 'provisioned', setup_url: 'https://gc.example/set-password?token=x' })
    await flushPromises()
    expect(toast.success).toHaveBeenCalledWith(
      expect.stringMatching(/^curator1: .*https:\/\/gc\.example\/set-password\?token=x$/),
      { duration: Infinity }
    )
  })

  it('reports a linked account as done', async () => {
    const result = await assign({ status: 'provisioned' })
    expect(result.getAttribute('role')).toBe('status')
    expect(result.className).not.toContain('warning')
    expect(result.textContent).not.toContain('Action needed')
  })

  it('signs out as an expired session, not as a choice of the user, on a 401', async () => {
    wrapper!.unmount()
    store.getAllUsers.mockRejectedValueOnce({ response: { status: 401 } })
    wrapper = mount(() => h(TooltipProvider, () => h(AdminUserManagement)), {
      global: { stubs: { AdminHeader: true } }
    })
    await flushPromises()
    expect(store.logout).toHaveBeenCalledWith('/', true)
  })
})
