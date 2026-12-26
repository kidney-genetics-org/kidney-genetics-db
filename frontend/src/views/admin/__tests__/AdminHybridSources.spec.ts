/**
 * The upload shows an indeterminate state, not a timer-driven percentage (#318), and a
 * Replace upload (deletes the provider's existing data) is confirmed first.
 */

import { describe, it, expect, vi, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import { h } from 'vue'
import { TooltipProvider } from '@/components/ui/tooltip'
import AdminHybridSources from '@/views/admin/AdminHybridSources.vue'
import * as ingestionApi from '@/api/admin/ingestion'

let finishUpload: (_v: unknown) => void = () => {}
vi.mock('@/api/admin/ingestion', () => ({
  getSourceStatus: vi.fn(async () => ({ data: { data: {} } })),
  listUploads: vi.fn(async () => ({ data: { data: [] } })),
  getAuditTrail: vi.fn(async () => ({ data: { data: [] } })),
  listIdentifiers: vi.fn(async () => ({ data: { data: { identifiers: [] } } })),
  deleteByIdentifier: vi.fn(),
  uploadSourceFile: vi.fn(() => new Promise(resolve => (finishUpload = resolve)))
}))
vi.mock('vue-sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
)

let wrapper: VueWrapper | undefined
afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
  vi.clearAllMocks()
})

async function mountWithFile() {
  wrapper = mount(() => h(TooltipProvider, () => h(AdminHybridSources)), {
    global: { stubs: { AdminHeader: true, AdminStatsCard: true } },
    attachTo: document.body
  })
  await flushPromises()
  const input = wrapper.find('input[type="file"]')
  Object.defineProperty(input.element, 'files', {
    value: [new File(['{}'], 'panels.json', { type: 'application/json' })]
  })
  await input.trigger('change')
}

const button = (text: string) =>
  [...document.querySelectorAll('button')].find(b => b.textContent?.includes(text)) as HTMLElement

describe('AdminHybridSources upload', () => {
  it('"Browse files" opens the hidden file picker', async () => {
    await mountWithFile()
    const input = document.querySelector('input[type="file"]')!
    const click = vi.spyOn(input, 'click').mockImplementation(() => {})
    button('Browse files').click()
    expect(click).toHaveBeenCalledTimes(1)
  })

  it('shows an indeterminate status while uploading, with no percentage', async () => {
    vi.useFakeTimers()
    await mountWithFile()
    button('Upload diagnostic panels file').click()
    await vi.advanceTimersByTimeAsync(1000)

    const status = wrapper!.find('[role="status"]')
    expect(status.text()).toContain('Uploading')
    expect(wrapper!.find('[role="progressbar"]').exists()).toBe(false)
    expect(wrapper!.text()).not.toMatch(/\d+%/)

    finishUpload({ data: { data: { status: 'success' } } })
    await flushPromises()
    expect(wrapper!.find('p[role="status"]').exists()).toBe(false)
    vi.useRealTimers()
  })

  it('asks before a Replace upload; Cancel uploads nothing', async () => {
    await mountWithFile()
    document.getElementById('mode-replace')!.click()
    await flushPromises()
    button('Replace with diagnostic panels file').click()
    await flushPromises()

    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain('deleted')
    button('Cancel').click()
    await flushPromises()
    expect(ingestionApi.uploadSourceFile).not.toHaveBeenCalled()

    button('Replace with diagnostic panels file').click()
    await flushPromises()
    button('Replace data').click()
    await flushPromises()
    expect(ingestionApi.uploadSourceFile).toHaveBeenCalledWith(
      'DiagnosticPanels',
      expect.any(File),
      null,
      'replace'
    )
  })
})

describe('AdminHybridSources deletion', () => {
  it('shows the progress and stays open if the server refuses', async () => {
    let refuse!: (_e: Error) => void
    vi.mocked(ingestionApi.deleteByIdentifier)
      .mockReturnValueOnce(new Promise((_, reject) => (refuse = reject)))
      .mockResolvedValueOnce({} as never)
    vi.mocked(ingestionApi.listIdentifiers).mockResolvedValueOnce({
      data: { data: { identifiers: [{ identifier: 'panel-a', gene_count: 3 }] } }
    } as never)
    wrapper = mount(() => h(TooltipProvider, () => h(AdminHybridSources)), {
      global: { stubs: { AdminHeader: true, AdminStatsCard: true } },
      attachTo: document.body
    })
    await flushPromises()
    const manage = [...document.querySelectorAll('[role="tab"]')].find(t =>
      t.textContent?.includes('Manage')
    ) as HTMLElement
    manage.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0 }))
    await flushPromises()
    ;[...document.querySelectorAll<HTMLElement>('tbody button')].at(-1)!.click()
    await flushPromises()
    const confirm = () =>
      [...document.querySelectorAll<HTMLElement>('[role="alertdialog"] button')].at(-1)!
    confirm().click()
    await flushPromises()
    expect(confirm().textContent).toContain('Deleting...')
    refuse(new Error('offline'))
    await flushPromises()
    expect(confirm().textContent?.trim()).toBe('Delete')
    confirm().click()
    await flushPromises()
    expect(document.querySelector('[role="alertdialog"]')).toBeNull()
  })
})

describe('AdminHybridSources lists', () => {
  it('never shows the rows of the other source', async () => {
    const answers: Record<string, (_v: never) => void> = {}
    vi.mocked(ingestionApi.listIdentifiers).mockImplementation(
      source => new Promise(resolve => (answers[source] = resolve))
    )
    const answer = async (source: string) => {
      answers[source]!({
        data: { data: { identifiers: [{ identifier: `${source}-row` }] } }
      } as never)
      await flushPromises()
    }
    wrapper = mount(() => h(TooltipProvider, () => h(AdminHybridSources)), {
      global: { stubs: { AdminHeader: true, AdminStatsCard: true } },
      attachTo: document.body
    })
    await flushPromises()
    const choose = async (role: string, text: string) => {
      const tab = [...document.querySelectorAll<HTMLElement>(`[role="${role}"]`)].find(t =>
        t.textContent?.includes(text)
      )!
      tab.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0 }))
      tab.click()
      await flushPromises()
    }
    await choose('tab', 'Manage')
    await answer('DiagnosticPanels')
    expect(document.body.textContent).toContain('DiagnosticPanels-row')

    // The old rows go at once: deleting one now would act on the new source
    await choose('tab', 'Literature')
    expect(document.body.textContent).not.toContain('DiagnosticPanels-row')

    await choose('tab', 'Diagnostic')
    await answer('DiagnosticPanels')
    await answer('Literature')
    expect(document.body.textContent).toContain('DiagnosticPanels-row')
    expect(document.body.textContent).not.toContain('Literature-row')
  })
})
