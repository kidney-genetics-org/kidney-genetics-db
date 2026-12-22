/* global XMLSerializer, Image, SVGSVGElement -- browser globals; the shared ESLint globals list predates them */
/**
 * What the gene-structure and protein-domain plots have in common: the ClinVar variant filters,
 * severity order, resolved token colours, the zoom buttons and the PNG download. Drawing stays in
 * each plot.
 */
import { computed, ref, shallowRef } from 'vue'
import { Download, SearchX, ZoomIn, ZoomOut } from 'lucide-vue-next'
import { select } from 'd3-selection'
import { zoomIdentity } from 'd3-zoom'
import type { ZoomBehavior } from 'd3-zoom'
import 'd3-transition'
import { SIGNIFICANCE, computedColor } from '@/components/gene/variantColors'

export interface PlotVariant {
  category?: string | null
  effect_category?: string | null
}

// SIGNIFICANCE is ordered most to least severe; unknown categories rank lowest
const SEVERITY_ORDER = Object.keys(SIGNIFICANCE)
export const severity = (category: string | null | undefined): number => {
  const i = SEVERITY_ORDER.indexOf(category ?? '')
  return i < 0 ? 0 : SEVERITY_ORDER.length - i
}

/** Most severe first (stable), so the first variant can stand for its position */
export const bySeverity = <T extends PlotVariant>(variants: T[]): T[] =>
  [...variants].sort((a, b) => severity(b.category) - severity(a.category))

interface VariantPlotOptions<T extends PlotVariant> {
  /** Element that holds the plot's SVG */
  container: () => HTMLElement | null
  variants: () => T[] | null | undefined
  geneSymbol: () => string | null | undefined
  maxZoom: number
  pngName: () => string
}

export function useVariantPlot<T extends PlotVariant>(options: VariantPlotOptions<T>) {
  // --- filters ---------------------------------------------------------------
  const colorBy = ref<'classification' | 'effect'>('classification')
  const selectedClassifications = ref(['pathogenic', 'likely_pathogenic'])
  const selectedEffects = ref(['truncating', 'missense', 'inframe', 'splice_region'])

  const allVariants = computed<T[]>(() => options.variants() ?? [])
  const hasVariants = computed(() => allVariants.value.length > 0)
  // Both dimensions apply; an empty selection in either shows nothing
  const filteredVariants = computed(() =>
    allVariants.value.filter(
      v =>
        selectedClassifications.value.includes(v.category ?? '') &&
        selectedEffects.value.includes(v.effect_category ?? '')
    )
  )

  const clinvarUrl = computed(
    () =>
      `https://www.ncbi.nlm.nih.gov/clinvar/?term=${encodeURIComponent(`${options.geneSymbol() ?? ''}[gene]`)}`
  )

  // --- colours ---------------------------------------------------------------
  // Resolved token colours: SVG attributes must survive PNG export, so no var() in the plot.
  // Memoised per CSS string (a DOM style read per lollipop per zoom frame); cleared per render
  const colorCache = new Map<string, string>()
  const plotColor = (css: string): string => {
    let color = colorCache.get(css)
    if (color === undefined) {
      color = computedColor(css, options.container())
      colorCache.set(css, color)
    }
    return color
  }
  const clearPlotColors = () => colorCache.clear()

  // --- zoom and download -------------------------------------------------------
  const zoomLevel = ref(1) // 1 = no zoom
  /** Set by the plot on every render */
  const zoomBehavior = shallowRef<ZoomBehavior<SVGSVGElement, unknown> | null>(null)
  const svgTransition = () => {
    const el = options.container()
    return el && select(el).select<SVGSVGElement>('svg').transition().duration(300)
  }
  const zoomBy = (factor: number) => {
    if (zoomBehavior.value) svgTransition()?.call(zoomBehavior.value.scaleBy, factor)
  }
  const resetZoom = () => {
    if (zoomBehavior.value) svgTransition()?.call(zoomBehavior.value.transform, zoomIdentity)
  }

  const downloadPng = () => {
    const svgEl = options.container()?.querySelector('svg')
    if (!svgEl) return

    const svgData = new XMLSerializer().serializeToString(svgEl)
    const canvas = document.createElement('canvas')
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    const img = new Image()
    canvas.width = svgEl.clientWidth * 2
    canvas.height = svgEl.clientHeight * 2
    ctx.scale(2, 2)

    img.onload = () => {
      ctx.fillStyle = plotColor('var(--background)')
      ctx.fillRect(0, 0, canvas.width, canvas.height)
      ctx.drawImage(img, 0, 0)
      const link = document.createElement('a')
      link.download = options.pngName()
      link.href = canvas.toDataURL('image/png')
      link.click()
    }
    img.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svgData)}`
  }

  const isZoomed = computed(() => zoomLevel.value > 1.01)
  const tools = computed(() => [
    {
      label: 'Zoom in',
      icon: ZoomIn,
      disabled: zoomLevel.value >= options.maxZoom,
      action: () => zoomBy(1.5)
    },
    { label: 'Zoom out', icon: ZoomOut, disabled: !isZoomed.value, action: () => zoomBy(0.67) },
    { label: 'Reset zoom', icon: SearchX, disabled: !isZoomed.value, action: resetZoom },
    { label: 'Download as PNG', icon: Download, disabled: false, action: downloadPng }
  ])

  return {
    colorBy,
    selectedClassifications,
    selectedEffects,
    allVariants,
    hasVariants,
    filteredVariants,
    clinvarUrl,
    plotColor,
    clearPlotColors,
    zoomLevel,
    zoomBehavior,
    resetZoom,
    tools
  }
}
