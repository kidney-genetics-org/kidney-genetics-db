import { EFFECTS, effectColor, significanceColor } from './variantColors'

export interface TooltipVariant {
  protein_change?: string | null
  cdna_change?: string | null
  category?: string | null
  effect_category?: string | null
  classification?: string | null
  review_status?: string | null
  accession?: string | null
}

export interface VariantTooltipOptions {
  title: string
  subtitle?: string
  pinned?: boolean
  resolveColor: (_css: string) => string
  emptyProteinLabel?: string
  isDiamond?: (_v: TooltipVariant) => boolean
  formatEffect?: (_v: TooltipVariant) => string
  moreHint?: (_count: number) => string
}

export function makeEl<K extends keyof globalThis.HTMLElementTagNameMap>(
  tag: K,
  cssText = '',
  text?: unknown
): globalThis.HTMLElementTagNameMap[K] {
  const node = document.createElement(tag)
  if (cssText) node.style.cssText = cssText
  if (text !== undefined) node.textContent = String(text)
  return node
}

/** Build ClinVar variant tooltip content as safe DOM nodes (hover & pinned). */
export function buildVariantTooltip(
  variants: TooltipVariant[],
  options: VariantTooltipOptions
): globalThis.DocumentFragment {
  const {
    title,
    subtitle,
    pinned = false,
    resolveColor,
    emptyProteinLabel = 'Unknown',
    isDiamond,
    formatEffect = v => EFFECTS[v.effect_category ?? '']?.label ?? 'Other',
    moreHint = count => `Click to see all ${count} variants`
  } = options

  const frag = document.createDocumentFragment()
  const count = variants.length

  frag.append(makeEl('div', 'font-weight: 600; margin-bottom: 4px;', title))

  if (subtitle) {
    const sub = makeEl('div', 'margin-bottom: 4px;')
    sub.append(makeEl('strong', '', subtitle))
    frag.append(sub)
  }

  for (const v of pinned ? variants : variants.slice(0, 3)) {
    const color = resolveColor(significanceColor(v.category))
    const variantEffectColor = resolveColor(effectColor(v.effect_category))
    const rawId = v.accession ? String(v.accession).replace('VCV', '').replace(/^0+/, '') : ''
    const clinvarId = /^\d+$/.test(rawId) ? rawId : ''

    const block = makeEl(
      'div',
      'border-top: 1px solid color-mix(in srgb, currentColor 15%, transparent); padding-top: 6px; margin-top: 6px;'
    )
    block.append(makeEl('div', 'font-weight: 600;', v.protein_change || emptyProteinLabel))
    if (v.cdna_change) {
      block.append(makeEl('div', 'font-size: 11px; opacity: 0.75;', v.cdna_change))
    }

    const badges = makeEl('div', 'font-size: 11px; margin-top: 2px;')
    const sigSpan = makeEl('span', 'font-weight: 500;')
    sigSpan.append(
      makeEl(
        'span',
        `display: inline-block; width: 8px; height: 8px; border-radius: 9999px; margin-right: 4px; background: ${color};`
      ),
      document.createTextNode(v.classification || 'Unknown')
    )
    const shapeCss = isDiamond?.(v)
      ? 'transform: rotate(45deg) scale(0.85);'
      : 'border-radius: 9999px;'
    const effSpan = makeEl('span', 'margin-left: 8px;')
    effSpan.append(
      makeEl(
        'span',
        `display: inline-block; width: 8px; height: 8px; ${shapeCss} margin-right: 4px; background: ${variantEffectColor};`
      ),
      document.createTextNode(formatEffect(v))
    )
    badges.append(sigSpan, effSpan)
    block.append(badges)

    const meta = makeEl('div', 'font-size: 10px; opacity: 0.75; margin-top: 2px;')
    if (v.review_status) {
      meta.append(document.createTextNode(v.review_status))
    }
    if (clinvarId) {
      meta.append(document.createTextNode(v.review_status ? ' • ' : ''))
      const link = makeEl('a', 'color: inherit; text-decoration: underline;', v.accession)
      link.href = `https://www.ncbi.nlm.nih.gov/clinvar/variation/${clinvarId}/`
      link.target = '_blank'
      link.rel = 'noopener noreferrer'
      meta.append(link)
    }
    block.append(meta)
    frag.append(block)
  }

  if (!pinned && count > 3) {
    frag.append(
      makeEl(
        'div',
        'font-size: 11px; opacity: 0.75; margin-top: 6px; font-style: italic;',
        moreHint(count)
      )
    )
  }

  return frag
}
