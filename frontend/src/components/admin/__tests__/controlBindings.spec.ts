/**
 * Real Switch/Checkbox controls must reach the submitted admin form values (#299).
 */

import { describe, it, expect, vi, afterEach } from 'vitest'
import { h } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import BackupCreateDialog from '@/components/admin/backups/BackupCreateDialog.vue'
import BackupDetailsDialog from '@/components/admin/backups/BackupDetailsDialog.vue'
import BackupFilters from '@/components/admin/backups/BackupFilters.vue'
import BackupRestoreDialog from '@/components/admin/backups/BackupRestoreDialog.vue'
import SettingEditDialog from '@/components/admin/settings/SettingEditDialog.vue'
import { TooltipProvider } from '@/components/ui/tooltip'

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
})

const clickButton = (text: string) =>
  [...document.querySelectorAll('button')].find(b => b.textContent?.includes(text))!.click()

describe('admin form switches', () => {
  it('backup create submits the toggled include options', async () => {
    wrapper = mount(BackupCreateDialog, {
      props: { modelValue: true },
      attachTo: document.body
    })
    await flushPromises()
    document.getElementById('include-logs')!.click()
    document.getElementById('include-cache')!.click()
    await flushPromises()
    clickButton('Create Backup')

    expect(wrapper.emitted('create')![0][0]).toMatchObject({
      includeLogs: true,
      includeCache: true
    })
  })
  it('backup restore shows enabled defaults and submits an unticked option', async () => {
    wrapper = mount(BackupRestoreDialog, {
      props: { modelValue: true, backup: { id: 1, filename: 'b.dump' } },
      attachTo: document.body
    })
    await flushPromises()
    const safety = document.getElementById('safety-backup')!
    expect(safety.getAttribute('aria-checked')).toBe('true')
    safety.click()
    await flushPromises()
    clickButton('Restore Database')

    expect(wrapper.emitted('restore')![0][0]).toEqual({
      createSafetyBackup: false,
      runAnalyze: true
    })
  })
  it('setting edit starts from a boolean value and submits the toggled one', async () => {
    const setting = { key: 'features.auto_update', value: true, value_type: 'boolean' }
    wrapper = mount(SettingEditDialog, {
      props: { modelValue: true, setting },
      attachTo: document.body
    })
    await flushPromises()
    const toggle = document.getElementById('setting-features.auto_update')!
    expect(toggle.getAttribute('aria-checked')).toBe('true')
    toggle.click()
    await flushPromises()
    clickButton('Save Changes')

    expect(wrapper.emitted('save')![0][0]).toEqual({ value: false, reason: '' })
  })

  it('setting edit drops unsaved input when it is closed and opened again', async () => {
    const setting = { key: 'features.auto_update', value: true, value_type: 'boolean' }
    wrapper = mount(SettingEditDialog, {
      props: { modelValue: true, setting },
      attachTo: document.body
    })
    await flushPromises()
    document.getElementById('setting-features.auto_update')!.click()
    await wrapper.setProps({ modelValue: false })
    await wrapper.setProps({ modelValue: true })
    await flushPromises()
    expect(
      document.getElementById('setting-features.auto_update')!.getAttribute('aria-checked')
    ).toBe('true')
  })
})

describe('backup list filters and details', () => {
  it('can filter for restored backups', async () => {
    wrapper = mount(BackupFilters, {
      props: { filters: { status: null, triggerSource: null } },
      attachTo: document.body,
      global: {
        stubs: {
          SelectContent: { template: '<div><slot /></div>' },
          SelectItem: { props: ['value'], template: '<i :data-value="value"><slot /></i>' }
        }
      }
    })
    expect(wrapper.find('[data-value="restored"]').text()).toBe('Restored')
  })

  it('does not mention parallel jobs, which no backup uses', async () => {
    const backup = { id: 1, filename: 'b.dump', status: 'completed', parallel_jobs: 4 }
    const dialog = () => h(BackupDetailsDialog, { modelValue: true, backup })
    wrapper = mount(() => h(TooltipProvider, dialog), {
      attachTo: document.body
    })
    await flushPromises()
    expect(document.body.textContent).toContain('b.dump')
    expect(document.body.textContent).not.toContain('Parallel Jobs')
  })
})
