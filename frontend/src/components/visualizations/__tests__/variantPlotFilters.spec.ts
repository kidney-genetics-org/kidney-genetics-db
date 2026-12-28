/**
 * Both variant plots: "None" under Effect shows no variants (it used to mean "no filter"), and a
 * protein position takes the colour of its most severe variant whatever order the API sends.
 */
import { describe, it, expect, vi, beforeAll, afterAll, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import GeneStructureVisualization from '../GeneStructureVisualization.vue'
import ProteinDomainVisualization from '../ProteinDomainVisualization.vue'

// jsdom cannot resolve color-mix(); the CSS string itself identifies the colour
vi.mock('@/components/gene/variantColors', async importOriginal => ({
  ...(await importOriginal<object>()),
  computedColor: (css: string) => css
}))
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    disconnect() {}
  }
)

const width = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
    configurable: true,
    get: () => 1000
  })
})
afterAll(() => {
  if (width) Object.defineProperty(HTMLElement.prototype, 'clientWidth', width)
})

let wrapper: VueWrapper<any>
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
})

const variant = (at: number, category: string) => ({
  position: at,
  genomic_start: at * 100,
  category,
  classification: category,
  effect_category: 'missense',
  protein_change: `p.${category}`,
  molecular_consequences: ['missense variant']
})
const variants = [variant(10, 'vus'), variant(10, 'pathogenic'), variant(50, 'pathogenic')]

const mountGene = () =>
  mount(GeneStructureVisualization, {
    props: {
      geneSymbol: 'GENE',
      ensemblData: {
        chromosome: '17',
        start: 1000,
        end: 11000,
        strand: '+',
        canonical_transcript: { exons: [{ exon_id: 'E1', start: 1000, end: 1100, length: 101 }] }
      },
      clinvarData: { genomic_variants: variants }
    },
    attachTo: document.body
  })
const mountProtein = () =>
  mount(ProteinDomainVisualization, {
    props: {
      uniprotData: { accession: 'P1', length: 200, domains: [] },
      clinvarData: { protein_variants: variants }
    },
    attachTo: document.body
  })

const press = async (group: string, label: string) => {
  await wrapper
    .get(`[aria-label="${group} filter"]`)
    .findAll('button')
    .find(b => b.text() === label)!
    .trigger('click')
  await flushPromises()
}

describe.each([
  ['gene structure', mountGene, '.variant-marker'],
  ['protein domains', mountProtein, '.lollipop-group circle']
])('%s variant filters', (_name, mountPlot, marker) => {
  it.each(['Effect', 'Classification'])('shows no variants after None under %s', async group => {
    wrapper = mountPlot()
    await flushPromises()
    expect(wrapper.findAll(marker)).toHaveLength(2)

    await press(group, 'None')
    expect(wrapper.findAll(marker)).toHaveLength(0)
    expect(wrapper.text()).toContain('0 shown of 3')

    await press(group, 'All')
    expect(wrapper.findAll(marker)).toHaveLength(2)
  })
})

describe('protein lollipops', () => {
  it('are coloured by the most severe variant at the position', async () => {
    wrapper = mountProtein()
    await press('Classification', 'All')
    const heads = wrapper.findAll('.lollipop-group circle')
    expect(heads.map(h => h.attributes('fill'))).toEqual(['var(--danger)', 'var(--danger)'])
  })
})
