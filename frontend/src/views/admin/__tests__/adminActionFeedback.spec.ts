/**
 * Every admin action says whether it worked, and why not: the reason comes from the API's
 * error body. Real API modules and composables run against a stubbed HTTP adapter.
 */

import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import type { Component, SetupContext } from 'vue'
import { h, ref } from 'vue'
import { AxiosError } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import { toast } from 'vue-sonner'
import apiClient from '@/api/client'
import { TooltipProvider } from '@/components/ui/tooltip'
import AdminBackups from '@/views/admin/AdminBackups.vue'
import AdminCacheManagement from '@/views/admin/AdminCacheManagement.vue'
import AdminPipeline from '@/views/admin/AdminPipeline.vue'
import AdminReleases from '@/views/admin/AdminReleases.vue'
import AdminSettings from '@/views/admin/AdminSettings.vue'

vi.mock('vue-sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn(), dismiss: vi.fn() }
}))
vi.mock('@/services/websocket', () => ({
  useWebSocket: () => ({
    connected: ref(true),
    connect: vi.fn(),
    disconnect: vi.fn(),
    subscribe: vi.fn(() => () => {})
  })
}))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
)

type Answer = { status?: number; data: unknown }
/** "METHOD path" -> answer; the middleware wraps errors as {error: {detail}} */
let routes: Record<string, Answer | (() => Answer | Promise<Answer>)>
const failure = (status: number, detail: string): Answer => ({
  status,
  data: { error: { type: 'http_error', message: 'Request failed', detail } }
})
/** A route that answers only when told to */
const pending = () => {
  let answer!: (_a: Answer) => void
  const promise = new Promise<Answer>(resolve => (answer = resolve))
  return { route: () => promise, answer }
}
const sent: { key: string; body: unknown }[] = []

apiClient.defaults.adapter = async config => {
  const key = `${config.method!.toUpperCase()} ${config.url!.split('?')[0]}`
  sent.push({ key, body: config.data ? JSON.parse(config.data) : undefined })
  const route = routes[key]
  if (!route) throw new AxiosError('Network Error', 'ERR_NETWORK', config)
  const { status = 200, data } = typeof route === 'function' ? await route() : route
  const response = {
    status,
    statusText: String(status),
    headers: {},
    config,
    data:
      config.responseType === 'blob'
        ? new Blob([typeof data === 'string' ? data : JSON.stringify(data)])
        : data
  }
  if (status >= 400) {
    throw new AxiosError(
      `Request failed with status code ${status}`,
      'ERR_BAD_REQUEST',
      config,
      null,
      response
    )
  }
  return response
}

let wrapper: VueWrapper | undefined
beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  sent.length = 0
  Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} })
})
afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
})

const HeaderStub = {
  setup:
    (_: unknown, { slots }: SetupContext) =>
    () =>
      h('div', slots.actions?.())
}
/** Blob bodies are read with real timers, so wait for a task and not only for microtasks */
const settle = async () => {
  await flushPromises()
  await new Promise(resolve => setTimeout(resolve, 20))
  await flushPromises()
}
async function show(view: Component) {
  wrapper = mount(() => h(TooltipProvider, () => h(view)), {
    global: { stubs: { AdminHeader: HeaderStub, DataSourceProgress: true } },
    attachTo: document.body
  })
  await settle()
}
const button = (name: string) =>
  [...document.querySelectorAll('button')].findLast(
    b => b.textContent?.trim() === name || b.getAttribute('aria-label') === name
  ) as HTMLElement
const click = async (name: string) => {
  button(name).click()
  await settle()
}
const messages = (kind: 'success' | 'error' | 'warning') =>
  vi.mocked(toast[kind]).mock.calls.map(c => String(c[0]))
const isOpen = (title: string) =>
  [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].some(d =>
    d.textContent?.includes(title)
  )

describe('database backups', () => {
  const backup = { id: 7, filename: 'b.dump', status: 'completed', trigger_source: 'manual_api' }
  beforeEach(() => {
    routes = {
      'GET /api/admin/backups/stats': { data: { total_backups: 1, retention_days: 7 } },
      'GET /api/admin/backups': { data: { backups: [backup], total: 1 } }
    }
  })

  it('confirms a restore', async () => {
    routes['POST /api/admin/backups/restore/7'] = { data: { success: true, backup_id: 7 } }
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    expect(messages('success')).toEqual(['Database restored from b.dump'])
    expect(isOpen('Restore Database Backup')).toBe(false)
  })

  it('asks for a restart when the restored schema is older', async () => {
    routes['POST /api/admin/backups/restore/7'] = {
      data: { success: true, backup_id: 7, migration_required: true }
    }
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    expect(messages('warning')[0]).toContain('restart the backend')
  })

  it('says so when the restored backup is from a newer version', async () => {
    routes['POST /api/admin/backups/restore/7'] = {
      data: { success: true, backup_id: 7, migration_required: false, newer_schema: true }
    }
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    expect(messages('warning')[0]).toContain('deploy that version')
  })

  it('gives the reason when a restore fails and keeps the dialog open', async () => {
    routes['POST /api/admin/backups/restore/7'] = failure(409, 'A pipeline run is active')
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    expect(messages('error')).toEqual(['Failed to restore the backup: A pipeline run is active'])
    expect(messages('success')).toEqual([])
    expect(isOpen('Restore Database Backup')).toBe(true)
  })

  it('does not call a restore failed when only the answer timed out', async () => {
    routes['POST /api/admin/backups/restore/7'] = { status: 504, data: '<html>Gateway</html>' }
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    expect(messages('error')).toEqual([])
    expect(messages('warning')[0]).toContain('may still restore the backup')
    expect(isOpen('Restore Database Backup')).toBe(false) // no second restore with one click
  })

  it('closes the create dialog when only the answer timed out', async () => {
    routes['POST /api/admin/backups/create'] = { status: 504, data: '<html>Gateway</html>' }
    await show(AdminBackups)
    await click('Create Backup')
    expect(document.getElementById('include-logs')).not.toBeNull()
    await click('Create Backup')
    expect(messages('warning')[0]).toContain('may still create the backup')
    expect(document.getElementById('include-logs')).toBeNull()
  })

  it('names the restored backup and leaves the dialog of another one open', async () => {
    routes['GET /api/admin/backups'] = {
      data: { backups: [backup, { ...backup, id: 9, filename: 'other.dump' }], total: 2 }
    }
    const restore = pending()
    routes['POST /api/admin/backups/restore/7'] = restore.route
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    await click('Cancel')
    await click('Restore backup other.dump')
    restore.answer({ data: { success: true } })
    await settle()
    expect(messages('success')).toEqual(['Database restored from b.dump'])
    expect(isOpen('other.dump')).toBe(true)
  })

  it('names the deleted backup and leaves the dialog of another one open', async () => {
    routes['GET /api/admin/backups'] = {
      data: { backups: [backup, { ...backup, id: 9, filename: 'other.dump' }], total: 2 }
    }
    const removal = pending()
    routes['DELETE /api/admin/backups/7'] = removal.route
    await show(AdminBackups)
    await click('Delete backup b.dump')
    await click('Delete')
    expect(isOpen('b.dump')).toBe(true) // with its progress, until the answer
    await click('Delete backup other.dump')
    removal.answer({ data: { success: true } })
    await settle()
    expect(messages('success')).toEqual(['Backup b.dump deleted'])
    expect(isOpen('other.dump')).toBe(true)
  })

  it('allows no second restore while one runs, also after another request finished', async () => {
    const restore = pending()
    routes['POST /api/admin/backups/restore/7'] = restore.route
    routes['GET /api/admin/backups/7/download'] = { data: 'dump' }
    await show(AdminBackups)
    await click('Restore backup b.dump')
    await click('Restore Database')
    await click('Cancel')
    await click('Download backup b.dump')
    expect(sent.at(-1)!.key).toBe('GET /api/admin/backups/7/download')
    await click('Restore backup b.dump')
    expect(button('Restore Database').hasAttribute('aria-disabled')).toBe(true)
    await click('Restore Database')
    expect(sent.filter(r => r.key.startsWith('POST'))).toHaveLength(1)

    restore.answer({ data: { success: true } })
    await settle()
    await click('Restore backup b.dump')
    expect(button('Restore Database').hasAttribute('aria-disabled')).toBe(false)
  })

  it('offers to restore a backup that was restored before', async () => {
    routes['GET /api/admin/backups'] = {
      data: { backups: [{ ...backup, status: 'restored' }], total: 1 }
    }
    await show(AdminBackups)
    expect(button('Restore backup b.dump').hasAttribute('disabled')).toBe(false)
  })

  it('confirms a created backup, and gives the reason when it fails', async () => {
    routes['POST /api/admin/backups/create'] = { data: { id: 8, filename: 'new.dump' } }
    await show(AdminBackups)
    await click('Create Backup')
    await click('Create Backup')
    expect(messages('success')).toEqual(['Backup new.dump created'])
    expect(sent.find(r => r.key.startsWith('POST'))!.body).not.toHaveProperty('parallel_jobs')

    routes['POST /api/admin/backups/create'] = failure(503, 'pg_dump: disk full')
    await click('Create Backup')
    await click('Create Backup')
    expect(messages('error')).toEqual(['Failed to create the backup: pg_dump: disk full'])
  })

  it('confirms a deleted backup, and gives the reason when it fails', async () => {
    routes['DELETE /api/admin/backups/7'] = failure(404, 'Backup not found')
    await show(AdminBackups)
    await click('Delete backup b.dump')
    await click('Delete')
    expect(messages('error')).toEqual(['Failed to delete the backup: Backup not found'])

    routes['DELETE /api/admin/backups/7'] = { data: { success: true } }
    await click('Delete backup b.dump')
    await click('Delete')
    expect(messages('success')).toEqual(['Backup b.dump deleted'])
  })

  it('reads the reason of a failed download from its blob body', async () => {
    routes['GET /api/admin/backups/7/download'] = failure(404, 'Backup file not found')
    await show(AdminBackups)
    await click('Download backup b.dump')
    expect(messages('error')).toEqual(['Failed to download the backup: Backup file not found'])
  })
})

describe('settings', () => {
  const setting = (extra: object) => ({
    id: 1,
    key: 'security.max_login_attempts',
    value: 5,
    value_type: 'number',
    category: 'security',
    description: '',
    requires_restart: false,
    is_sensitive: false,
    is_readonly: false,
    ...extra
  })
  const list = (...settings: object[]) => {
    routes = {
      'GET /api/admin/settings/stats': { data: { total: settings.length } },
      'GET /api/admin/settings/': { data: { settings } }
    }
  }
  const row = (key: string) =>
    [...document.querySelectorAll('tbody tr')].find(r => r.textContent?.includes(key))!

  it('confirms a save, and keeps the reason text when it fails', async () => {
    list(setting({}))
    routes['PUT /api/admin/settings/1'] = failure(400, 'must be a whole number from 1 to 100')
    await show(AdminSettings)
    await click('Edit security.max_login_attempts')
    const type = (id: string, value: string) => {
      const field = document.getElementById(id) as HTMLElement & { value: string }
      field.value = value
      field.dispatchEvent(new Event('input'))
    }
    type('setting-security.max_login_attempts', '200')
    type('change-reason', 'lock out sooner')
    await settle()
    await click('Save Changes')
    expect(messages('error')).toEqual([
      'Failed to save security.max_login_attempts: must be a whole number from 1 to 100'
    ])
    expect(
      (document.getElementById('change-reason') as HTMLElement & { value: string }).value
    ).toBe('lock out sooner')

    routes['PUT /api/admin/settings/1'] = { data: { setting: { requires_restart: false } } }
    type('setting-security.max_login_attempts', '20')
    await settle()
    await click('Save Changes')
    expect(sent.findLast(r => r.key.startsWith('PUT'))!.body).toEqual({
      value: 20,
      change_reason: 'lock out sooner'
    })
    expect(messages('success')).toEqual(['security.max_login_attempts saved'])
  })

  it('leaves the dialog of another setting open when an earlier save arrives', async () => {
    list(setting({}), setting({ id: 2, key: 'security.jwt_expire_minutes', value: 30 }))
    const save = pending()
    routes['PUT /api/admin/settings/1'] = save.route
    await show(AdminSettings)
    await click('Edit security.max_login_attempts')
    const field = document.getElementById('setting-security.max_login_attempts') as HTMLElement & {
      value: string
    }
    field.value = '20'
    field.dispatchEvent(new Event('input'))
    await settle()
    await click('Save Changes')
    await click('Cancel')
    await click('Edit security.jwt_expire_minutes')
    save.answer({ data: { setting: { requires_restart: false } } })
    await settle()
    expect(messages('success')).toEqual(['security.max_login_attempts saved'])
    expect(document.getElementById('setting-security.jwt_expire_minutes')).not.toBeNull()
  })

  it('never shows the history of another setting, and says why one cannot load', async () => {
    list(setting({}), setting({ id: 2, key: 'security.jwt_expire_minutes' }))
    const history = pending()
    routes['GET /api/admin/settings/1/history'] = history.route
    routes['GET /api/admin/settings/2/history'] = failure(500, 'History is unavailable')
    await show(AdminSettings)
    await click('History of security.max_login_attempts')
    await click('Close')
    await click('History of security.jwt_expire_minutes')
    history.answer({
      data: { history: [{ id: 1, changed_at: '2026-11-01T10:00:00Z', change_reason: 'first' }] }
    })
    await settle()
    const dialog = document.querySelector('[role="dialog"]')!.textContent
    expect(dialog).not.toContain('first')
    expect(dialog).not.toContain('No change history')
    expect(dialog).toContain('History is unavailable')
  })

  it('shows which settings the server environment decides and which nothing reads', async () => {
    list(
      setting({ value: 5, effective_value: 8, is_applied: true, env_var: 'MAX_LOGIN_ATTEMPTS' }),
      setting({
        id: 2,
        key: 'backup.retention_days',
        value: 7,
        effective_value: 14,
        is_readonly: true,
        is_applied: false,
        env_var: 'BACKUP_RETENTION_DAYS',
        requires_restart: true
      }),
      setting({
        id: 3,
        key: 'cache.cleanup_interval',
        value: 3600,
        effective_value: null,
        is_readonly: true,
        is_applied: false,
        env_var: null
      })
    )
    await show(AdminSettings)
    const editable = row('security.max_login_attempts')
    expect(editable.querySelector('code')!.textContent).toBe('8')
    expect(button('Edit security.max_login_attempts').hasAttribute('disabled')).toBe(false)

    const environment = row('backup.retention_days')
    expect(environment.textContent).toContain('14')
    expect(environment.textContent).toContain('BACKUP_RETENTION_DAYS')
    expect(environment.textContent).not.toContain('Restart required')
    expect(button('Edit backup.retention_days').hasAttribute('disabled')).toBe(true)

    const unused = row('cache.cleanup_interval')
    expect(unused.textContent).toContain('Not used')
    expect(unused.textContent).toContain('3600')
  })

  it('leaves settings of a backend without these fields as they were', async () => {
    list(setting({ requires_restart: true }))
    await show(AdminSettings)
    const text = row('security.max_login_attempts').textContent
    expect(text).toContain('Restart required')
    expect(text).not.toContain('Not used')
    expect(text).not.toContain('Set on the server')
  })
})

describe('data releases', () => {
  const draft = { id: 1, version: '2026.11', status: 'draft', release_notes: '' }

  it('gives the reason when publishing is refused and shows the state on the server', async () => {
    let status = 'draft'
    routes = {
      'GET /api/releases/': () => ({ data: { data: [{ ...draft, status }] } }),
      'POST /api/releases/1/publish': () => {
        status = 'publishing'
        return failure(409, '2026.11 is being published')
      }
    }
    await show(AdminReleases)
    await click('Publish 2026.11')
    await click('Publish Release')
    expect(messages('error')).toEqual(['Failed to publish release: 2026.11 is being published'])
    expect(isOpen('Publish Release 2026.11')).toBe(false) // it asked about the old state
    expect(document.querySelector('tbody')!.textContent).toContain('Publishing')
  })

  it('does not call publishing failed when only the answer timed out', async () => {
    routes = {
      'GET /api/releases/': { data: { data: [draft] } },
      'POST /api/releases/1/publish': { status: 504, data: '<html>Gateway</html>' }
    }
    await show(AdminReleases)
    await click('Publish 2026.11')
    await click('Publish Release')
    expect(messages('error')).toEqual([])
    expect(messages('warning')[0]).toContain('2026.11 may still be being published')
    expect(isOpen('Publish Release 2026.11')).toBe(false) // no second attempt with one click
  })

  it('shows what the server says about an unknown DOI outcome', async () => {
    const reason = 'Zenodo did not confirm whether the DOI was minted. Publish again later'
    routes = {
      'GET /api/releases/': { data: { data: [draft] } },
      'POST /api/releases/1/publish': failure(503, reason)
    }
    await show(AdminReleases)
    await click('Publish 2026.11')
    await click('Publish Release')
    expect(messages('error')).toEqual([`Failed to publish release: ${reason}`])
  })

  it('leaves the question about another release open when an earlier answer arrives', async () => {
    const publish = pending()
    routes = {
      'GET /api/releases/': {
        data: { data: [draft, { ...draft, id: 2, version: '2026.12' }] }
      },
      'POST /api/releases/1/publish': publish.route
    }
    await show(AdminReleases)
    await click('Publish 2026.11')
    await click('Publish Release')
    await click('Publish 2026.12')
    publish.answer({ data: { ...draft, status: 'published' } })
    await settle()
    expect(isOpen('Publish Release 2026.12')).toBe(true)
    expect(messages('success')).toEqual(['Release 2026.11 published successfully'])
  })

  it('shows the progress of publishing and deleting in their dialogs', async () => {
    const publish = pending()
    const removal = pending()
    routes = {
      'GET /api/releases/': { data: { data: [draft] } },
      'POST /api/releases/1/publish': publish.route,
      'DELETE /api/releases/1': removal.route
    }
    await show(AdminReleases)
    await click('Publish 2026.11')
    await click('Publish Release')
    const confirm = button('Publishing...')
    confirm.focus()
    await click('Publishing...')
    expect(sent.filter(s => s.key.endsWith('/publish'))).toHaveLength(1)
    // Still focusable: otherwise Tab would continue behind the open dialog
    expect(document.activeElement).toBe(confirm)
    expect(confirm.getAttribute('aria-disabled')).toBe('true')
    publish.answer({ data: draft })
    await settle()
    expect(isOpen('Publish Release 2026.11')).toBe(false)

    await click('Delete 2026.11')
    await click('Delete')
    expect(button('Deleting...').getAttribute('aria-disabled')).toBe('true')
    removal.answer(failure(409, 'Not a draft any more'))
    await settle()
    expect(isOpen('Delete Release?')).toBe(true)
  })

  it('takes 2026.10 for later than 2026.9', async () => {
    const versions = ['2026.9', '2026.10', '2025.12']
    routes = {
      'GET /api/releases/': {
        data: { data: versions.map((version, id) => ({ ...draft, id, version })) }
      }
    }
    await show(AdminReleases)
    const latest = [...document.querySelectorAll('*')].findLast(e =>
      /^\s*Latest/.test(e.textContent ?? '')
    )!
    expect(latest.parentElement!.textContent).toContain('2026.10')
  })

  it('offers only a new publish attempt while a release is being published', async () => {
    routes = {
      'GET /api/releases/': { data: { data: [{ ...draft, status: 'publishing' }] } }
    }
    await show(AdminReleases)
    const actions = [...document.querySelectorAll('tbody button')].map(b =>
      b.getAttribute('aria-label')
    )
    expect(actions).toEqual(['Publish again 2026.11', 'Details 2026.11'])
    expect(document.querySelector('tbody')!.textContent).toContain('Publishing')
  })
})

describe('cache management', () => {
  const stats = { hit_rate: 0.5, total_entries: 5 }
  beforeEach(() => {
    routes = {
      'GET /api/admin/cache/stats': { data: stats },
      'GET /api/admin/cache/health': { data: { status: 'healthy', namespaces: ['http'] } },
      'GET /api/admin/cache/stats/http': {
        data: { namespace: 'http', total_entries: 5, total_size_bytes: 1048576 }
      }
    }
  })

  it('reports what the server cleared, or why it did not', async () => {
    routes['DELETE /api/admin/cache'] = {
      data: { success: true, message: 'Cleared all namespaces: 5 database and 3 memory entries' }
    }
    await show(AdminCacheManagement)
    await click('Clear All Cache')
    await click('Clear Cache')
    expect(messages('success')).toEqual(['Cleared all namespaces: 5 database and 3 memory entries'])

    routes['DELETE /api/admin/cache'] = failure(500, 'Cache database is unavailable')
    await click('Clear All Cache')
    await click('Clear Cache')
    expect(messages('error')).toEqual(['Failed to clear cache: Cache database is unavailable'])
    expect(isOpen('clear ALL cache entries')).toBe(true) // to try again
  })

  it('opens the details of a namespace', async () => {
    await show(AdminCacheManagement)
    await click('Details for http')
    expect(isOpen('Namespace: http')).toBe(true)
    expect(document.querySelector('[role="dialog"]')!.textContent).toContain('1.00 MB')
  })

  it('reports an outage once and not on every poll', async () => {
    vi.useFakeTimers()
    try {
      wrapper = mount(() => h(TooltipProvider, () => h(AdminCacheManagement)), {
        global: { stubs: { AdminHeader: HeaderStub } }
      })
      await flushPromises()
      delete routes['GET /api/admin/cache/stats']
      await vi.advanceTimersByTimeAsync(150_000)
      expect(messages('error').filter(m => m.includes('statistics'))).toHaveLength(1)

      routes['GET /api/admin/cache/stats'] = { data: stats }
      await vi.advanceTimersByTimeAsync(30_000)
      expect(toast.dismiss).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('pipeline "Run All"', () => {
  const source = (source_name: string) => ({
    source_name,
    category: 'data_source',
    status: 'idle'
  })
  const failing = (...names: string[]) => {
    routes = {
      'GET /api/progress/status': { data: { data: [source('HPO'), source('PanelApp')] } },
      'POST /api/progress/trigger/HPO': { data: {} },
      'POST /api/progress/trigger/PanelApp': { data: {} }
    }
    for (const name of names) {
      routes[`POST /api/progress/trigger/${name}`] = failure(409, `${name} is already running`)
    }
  }
  const runAll = async () => {
    await show(AdminPipeline)
    await click('Run All Data Sources')
    await click('Run All')
  }

  it('does not claim success when every source failed', async () => {
    failing('HPO', 'PanelApp')
    await runAll()
    expect(messages('success')).toEqual([])
    expect(messages('error')).toHaveLength(2)
    expect(messages('error')[0]).toContain('HPO is already running')
  })

  it('counts the sources that started when some failed', async () => {
    failing('HPO')
    await runAll()
    expect(messages('success')).toHaveLength(1)
    expect(messages('warning')).toEqual(['Started 1 of 2 data sources'])
  })

  it('confirms when all started', async () => {
    failing()
    await runAll()
    expect(messages('success')).toContain('All data sources triggered')
  })
})
