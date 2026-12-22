/** One-shot Gene Curator import page (#448) */

import { describe, it, expect, vi, afterEach } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import AdminGeneCuratorImport from '@/views/admin/AdminGeneCuratorImport.vue'
import { importGeneCuratorExport } from '@/api/admin/geneCurator'
import { toast } from 'vue-sonner'

vi.mock('@/api/admin/geneCurator', () => ({ importGeneCuratorExport: vi.fn() }))
vi.mock('@/api/auth', () => ({
  getAllUsers: vi.fn(async () => [{ id: 12, username: 'expert', full_name: 'Ada Expert' }])
}))
vi.mock('vue-sonner', () => ({
  toast: { success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn() }
}))
const upload = vi.mocked(importGeneCuratorExport)

const ref = (id: string, symbol: string) => ({
  curation_id: `11111111-0000-4000-8000-0000000000${id}`,
  gene_symbol: symbol,
  hgnc_id: `HGNC:${id}`,
  entity_key: `MONDO:00000${id}|AR`
})

let wrapper: VueWrapper | undefined
afterEach(() => {
  wrapper?.unmount()
  vi.clearAllMocks()
})

async function mountPage(withFile = true) {
  wrapper = mount(AdminGeneCuratorImport, {
    global: { stubs: { AdminHeader: true, RouterLink: RouterLinkStub } }
  })
  if (withFile) {
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', {
      value: [new File(['{}'], 'export.json', { type: 'application/json' })]
    })
    await input.trigger('change')
  }
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  return wrapper
}

describe('AdminGeneCuratorImport', () => {
  it('renders a labelled file input and says where imports land', () => {
    wrapper = mount(AdminGeneCuratorImport, {
      global: { stubs: { AdminHeader: true, RouterLink: RouterLinkStub } }
    })
    expect(wrapper.find('label[for="gc-export-file"]').exists()).toBe(true)
    expect(wrapper.find('#gc-export-file').attributes('accept')).toContain('.json')
    expect(wrapper.text()).toContain('gene-curator-import')
    expect(wrapper.find('[aria-live="polite"]').exists()).toBe(true)
  })

  it('asks for a file instead of uploading nothing', async () => {
    const w = await mountPage(false)
    expect(upload).not.toHaveBeenCalled()
    expect(w.find('[data-testid="gc-failure"]').text()).toContain('Choose a file first')
  })

  it('shows every report group with record links and reasons', async () => {
    upload.mockResolvedValue({
      data: {
        rows: 7,
        created: [{ ...ref('01', 'PKD1'), record_id: 7 }],
        already_imported: [{ ...ref('02', 'PKD2'), record_id: 3 }],
        replaced: [{ ...ref('06', 'UMOD'), record_id: 4 }],
        conflicts: [
          {
            ...ref('03', 'NPHS1'),
            reason: 'a KGDB record exists',
            existing_record_id: 9,
            existing_source: 'kgdb',
            existing_status: 'published'
          }
        ],
        rejected: [{ ...ref('04', 'COL4A5'), reason: "unknown MOI 'HP:0000001'" }],
        genes_not_in_kgdb: [ref('05', 'NOTAGENE')],
        dropped_fields: [{ ...ref('01', 'PKD1'), fields: ['diagnostics.foo'] }]
      }
    } as never)
    const w = await mountPage()
    expect(upload).toHaveBeenCalledWith(expect.any(File))
    expect(toast.success).toHaveBeenCalled()
    const group = (key: string) => w.find(`[data-testid="gc-${key}"]`).text()
    expect(group('created')).toContain('Record #7')
    expect(group('already_imported')).toContain('Record #3')
    expect(group('replaced')).toContain('Record #4')
    expect(group('conflicts')).toContain('Record #9')
    expect(group('conflicts')).toContain('a KGDB record exists (kgdb, published)')
    expect(group('rejected')).toContain("unknown MOI 'HP:0000001'")
    expect(group('genes_not_in_kgdb')).toContain('HGNC:05')
    expect(group('dropped_fields')).toContain('diagnostics.foo')
    // Record numbers are text: only the intro links to the workflow list
    expect(w.findAllComponents(RouterLinkStub)).toHaveLength(1)
    // Screen readers hear the summary, not every row
    expect(w.find('[aria-live="polite"]').text()).toContain('7 curations in the file, 2 imported')
    expect(w.find('[aria-live="polite"] [data-testid="gc-created"]').exists()).toBe(false)
  })

  it('does not report a run that imported nothing as a success', async () => {
    const none = { created: [], conflicts: [], genes_not_in_kgdb: [], dropped_fields: [] }
    upload.mockResolvedValue({
      data: { ...none, rows: 1, already_imported: [ref('02', 'PKD2')], rejected: [] }
    } as never)
    await mountPage()
    expect(toast.success).not.toHaveBeenCalled()
    expect(toast.info).toHaveBeenCalledWith('Imported 0 of 1 curations')
  })

  it('lists the schema paths of a 422', async () => {
    upload.mockRejectedValue({
      response: {
        status: 422,
        data: {
          error: {
            message: "Validation failed for 'file': not a Gene Curator export v1: ...",
            details: {
              errors: ['$[0].items[0].hgnc_id: required', "$[0].export_version: must be '1'"]
            }
          }
        }
      }
    })
    const w = await mountPage()
    const items = w.findAll('[data-testid="gc-failure"] li').map(li => li.text())
    expect(items).toEqual(['$[0].items[0].hgnc_id: required', "$[0].export_version: must be '1'"])
    expect(w.find('[data-testid="gc-failure"]').text()).toContain('Not a Gene Curator export v1')
  })

  it('explains a network error', async () => {
    upload.mockRejectedValue(new Error('Network Error'))
    const w = await mountPage()
    expect(w.find('[data-testid="gc-failure"]').text()).toContain('Could not reach the server')
  })

  it('says that uploading again can take a sign-off away', () => {
    wrapper = mount(AdminGeneCuratorImport, {
      global: { stubs: { AdminHeader: true, RouterLink: RouterLinkStub } }
    })
    expect(wrapper.text()).not.toContain('re-uploading is safe')
    expect(wrapper.find('[data-testid="gc-reupload"]').text()).toContain('sign-off is lost')
  })

  it('shows prominently which records lost whose sign-off', async () => {
    const changed = { record_id: 4, changed_fields: ['evidence_summary'] }
    const signed = { signed_off_at: '2026-11-03T10:00:00Z', ...changed }
    upload.mockResolvedValue({
      data: {
        rows: 2,
        replaced: [
          { ...ref('06', 'UMOD'), ...changed },
          { ...ref('07', 'NPHS1'), ...changed, record_id: 5 }
        ],
        sign_offs_reset: [
          { ...ref('06', 'UMOD'), ...signed, sign_off: 'human_review', signed_off_by: 12 },
          {
            ...ref('07', 'NPHS1'),
            ...signed,
            record_id: 5,
            sign_off: 'publication',
            signed_off_by: 99
          }
        ]
      }
    } as never)
    const w = await mountPage()
    const alert = w.find('[data-testid="gc-sign_offs_reset"]')
    expect(alert.attributes('role')).toBe('alert')
    const rows = alert.findAll('li').map(li => li.text().replace(/\s+/g, ' '))
    expect(rows[0]).toContain('UMOD')
    expect(rows[0]).toContain('Record #4')
    expect(rows[0]).toMatch(/Reviewed by Ada Expert on .*2026/)
    expect(rows[1]).toContain('Record #5')
    expect(rows[1]).toContain('Published by user #99')
    expect(alert.findComponent(RouterLinkStub).props('to')).toBe('/curation/associations/UMOD')
    expect(w.find('[data-testid="gc-replaced"]').text()).toContain('Changed: evidence summary')
    expect(w.find('[aria-live="polite"]').text()).toContain('2 imported, 2 lost a sign-off')
    expect(toast.success).not.toHaveBeenCalled()
    expect(vi.mocked(toast.warning).mock.calls[0]![0]).toContain('2 lost a sign-off')
  })

  it('reports an import that only updated credit or links as a change', async () => {
    upload.mockResolvedValue({
      data: {
        rows: 1,
        metadata_updated: [
          { ...ref('06', 'UMOD'), record_id: 4, changed_fields: ['external_url', 'ai_agents'] }
        ]
      }
    } as never)
    const w = await mountPage()
    const group = w.find('[data-testid="gc-metadata_updated"]').text()
    expect(group).toContain('Record #4')
    expect(group).toContain('Changed: external url, ai agents')
    expect(w.find('[aria-live="polite"]').text()).toContain('1 updated (credit or links only)')
    expect(toast.success).toHaveBeenCalledWith(
      'Imported 0 of 1 curations, updated credit or links of 1'
    )
  })

  it('shows which record a rejected re-import left as it was', async () => {
    upload.mockResolvedValue({
      data: {
        rows: 1,
        rejected: [{ ...ref('06', 'UMOD'), record_id: 4, reason: 'evidence is null: kept' }]
      }
    } as never)
    const group = (await mountPage()).find('[data-testid="gc-rejected"]').text()
    expect(group).toContain('Record #4')
    expect(group).toContain('evidence is null: kept')
  })
})
