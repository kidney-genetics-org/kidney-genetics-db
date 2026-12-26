/** Filters and severity order shared by the gene-structure and protein-domain plots. */
import { describe, it, expect } from 'vitest'
import { bySeverity, severity, useVariantPlot } from '../useVariantPlot'
import { EFFECTS, SIGNIFICANCE } from '@/components/gene/variantColors'

const variants = [
  { id: 1, category: 'pathogenic', effect_category: 'missense' },
  { id: 2, category: 'pathogenic', effect_category: 'synonymous' },
  { id: 3, category: 'benign', effect_category: 'missense' }
]
const plot = () =>
  useVariantPlot({
    container: () => null,
    variants: () => variants,
    geneSymbol: () => 'PKD1',
    maxZoom: 20,
    pngName: () => 'x.png'
  })
const ids = (p: ReturnType<typeof plot>) => p.filteredVariants.value.map(v => v.id)

describe('useVariantPlot', () => {
  it('starts on P/LP protein-altering variants and applies both filters', () => {
    const p = plot()
    expect(ids(p)).toEqual([1])
    p.selectedClassifications.value = Object.keys(SIGNIFICANCE)
    expect(ids(p)).toEqual([1, 3])
    p.selectedEffects.value = Object.keys(EFFECTS)
    expect(ids(p)).toEqual([1, 2, 3])
  })

  it('shows nothing when either filter is set to None', () => {
    const p = plot()
    p.selectedEffects.value = []
    expect(ids(p)).toEqual([])
    p.selectedEffects.value = Object.keys(EFFECTS)
    p.selectedClassifications.value = []
    expect(ids(p)).toEqual([])
  })

  it('orders variants most severe first, unknown categories last, without mutating', () => {
    const list = ['other', 'benign', 'vus', 'pathogenic'].map(category => ({ category }))
    expect(bySeverity(list).map(v => v.category)).toEqual(['pathogenic', 'vus', 'benign', 'other'])
    expect(list[0]!.category).toBe('other')
    expect(severity('likely_pathogenic')).toBeGreaterThan(severity('vus'))
    expect(severity(undefined)).toBe(0)
  })

  it('enables the zoom buttons from the zoom level', () => {
    const p = plot()
    const disabled = () => p.tools.value.map(t => t.disabled)
    expect(disabled()).toEqual([false, true, true, false])
    p.zoomLevel.value = 20
    expect(disabled()).toEqual([true, false, false, false])
  })
})
