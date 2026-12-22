/**
 * An admin finds the genes nobody can review, and returns them to the pool or gives them to
 * another reviewer.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { h } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { toast } from 'vue-sonner'
import apiClient from '@/api/client'
import type { OpenAssignment } from '@/api/admin/reviewAssignments'
import ReviewAssignments from '@/components/admin/ReviewAssignments.vue'
import { TooltipProvider } from '@/components/ui/tooltip'

vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/api/auth', () => ({
  getAllUsers: vi.fn(async () => [
    { id: 1, username: 'gone', full_name: 'Gone Expert', role: 'reviewer', is_active: false },
    { id: 2, username: 'ada', full_name: 'Ada Expert', role: 'reviewer', is_active: true },
    { id: 3, username: 'bea', full_name: 'Bea Curator', role: 'curator', is_active: true },
    { id: 4, username: 'vic', full_name: 'Vic Viewer', role: 'viewer', is_active: true }
  ])
}))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

const assignment = (id: number, over: Partial<OpenAssignment> = {}): OpenAssignment => ({
  assignment_id: id,
  gene_symbol: `GENE${id}`,
  reviewer_id: 2,
  reviewer_name: 'Ada Expert',
  reviewer_eligible: true,
  batch_number: 1,
  clinical_group: 'cyst_cilio',
  assigned_at: '2026-11-01T10:00:00Z',
  due_at: '2026-12-30T10:00:00Z',
  overdue: false,
  ...over
})
const stuck = assignment(3, {
  gene_symbol: 'UMOD',
  reviewer_id: 1,
  reviewer_name: 'Gone Expert',
  reviewer_eligible: false
})
const released = {
  assignment_id: 3,
  gene_symbol: 'UMOD',
  previous_reviewer_id: 1,
  previous_reviewer_name: 'Gone Expert',
  released_associations: 2,
  new_batch: null
}

const get = vi.spyOn(apiClient, 'get')
const post = vi.spyOn(apiClient, 'post')
const changed = vi.fn()
let wrapper: VueWrapper | undefined

const show = async (rows: OpenAssignment[]) => {
  get.mockResolvedValue({ data: rows })
  wrapper = mount(() => h(TooltipProvider, () => h(ReviewAssignments, { onChanged: changed })), {
    attachTo: document.body
  })
  await flushPromises()
}
const click = async (name: string) => {
  const target = [...document.querySelectorAll('button')].findLast(
    b => b.textContent?.trim() === name || b.getAttribute('aria-label') === name
  )!
  target.click()
  await flushPromises()
}
const genes = () =>
  [...document.querySelectorAll('tbody tr')].map(r => r.querySelector('td')!.textContent)
const dialog = () => document.querySelector('[role="alertdialog"]')
const pick = async (selector: string, value: string, event: string) => {
  const field = dialog()!.querySelector(selector) as HTMLElement & { value: string }
  field.value = value
  field.dispatchEvent(new Event(event))
  await flushPromises()
}

beforeEach(() => vi.clearAllMocks())
afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
})

describe('ReviewAssignments', () => {
  it('lists stuck genes first, then overdue ones, and marks both', async () => {
    await show([assignment(1), assignment(2, { overdue: true }), stuck])
    expect(get).toHaveBeenCalledWith('/api/admin/reviews/assignments')
    expect(genes()).toEqual(['UMOD', 'GENE2', 'GENE1'])
    const rows = [...document.querySelectorAll('tbody tr')]
    expect(rows[0]!.textContent).toContain('Cannot review')
    expect(rows[1]!.textContent).toContain('Overdue')
    expect(rows.map(r => r.className.includes('bg-warning'))).toEqual([true, true, false])
  })

  it('never hides a gene that needs attention behind Show all', async () => {
    const overdue = Array.from({ length: 12 }, (_, i) => assignment(i + 10, { overdue: true }))
    await show([assignment(1), ...overdue])
    expect(genes()).toHaveLength(12)
    expect(genes()).not.toContain('GENE1')
    await click('Show all 13')
    expect(genes()).toContain('GENE1')
  })

  it('returns a gene to the pool only after confirmation', async () => {
    await show([stuck])
    await click('Release or reassign UMOD')
    expect(dialog()!.textContent).toContain('from Gone Expert')
    expect(post).not.toHaveBeenCalled()

    post.mockResolvedValueOnce({ data: released })
    get.mockResolvedValue({ data: [] })
    await click('Return to pool')
    expect(post).toHaveBeenCalledWith('/api/admin/reviews/assignments/3/release', {})
    expect(toast.success).toHaveBeenCalledWith('UMOD returned to the pool', expect.anything())
    expect(changed).toHaveBeenCalled()
    expect(dialog()).toBeNull()
    expect(document.body.textContent).toContain('No gene is assigned right now')
  })

  it('reassigns a gene to an active reviewer with a deadline', async () => {
    await show([stuck])
    await click('Release or reassign UMOD')
    const options = [...dialog()!.querySelectorAll('option')].map(o => o.textContent?.trim())
    expect(options).toEqual([
      'None: return to the pool',
      'Ada Expert (reviewer)',
      'Bea Curator (curator)'
    ])
    await pick('#release-to', '3', 'change')
    await pick('#release-due', '200', 'input')
    await click('Reassign')
    expect(post).not.toHaveBeenCalled()

    await pick('#release-due', '14', 'input')
    post.mockResolvedValueOnce({
      data: { ...released, new_batch: { reviewer_name: 'Bea Curator' } }
    })
    await click('Reassign')
    expect(post).toHaveBeenCalledWith('/api/admin/reviews/assignments/3/release', {
      reassign_to: 3,
      due_days: 14
    })
    expect(toast.success).toHaveBeenCalledWith(
      'UMOD reassigned from Gone Expert to Bea Curator',
      expect.anything()
    )
  })

  it('keeps the dialog open with the reason when the release is refused', async () => {
    await show([stuck])
    await click('Release or reassign UMOD')
    post.mockRejectedValueOnce({
      response: { status: 409, data: { error: { detail: 'The assignment is already closed' } } }
    })
    await click('Return to pool')
    expect(dialog()!.textContent).toContain('The assignment is already closed')
    expect(toast.success).not.toHaveBeenCalled()
  })

  it('says why the list cannot load instead of showing it empty', async () => {
    get.mockRejectedValueOnce({ response: { data: { error: { detail: 'Admins only' } } } })
    wrapper = mount(() => h(TooltipProvider, () => h(ReviewAssignments)), {
      attachTo: document.body
    })
    await flushPromises()
    expect(document.body.textContent).toContain('Admins only')
    expect(document.body.textContent).not.toContain('No gene is assigned')
  })
})
