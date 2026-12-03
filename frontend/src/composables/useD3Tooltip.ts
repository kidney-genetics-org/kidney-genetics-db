/**
 * D3 Tooltip Composable
 *
 * Provides reusable tooltip functionality for D3 visualizations.
 * Supports pinning tooltips on click for interactive content (links, scrolling).
 */

import { select } from 'd3-selection'
import type { Selection } from 'd3-selection'
import 'd3-transition'
import { ref, onUnmounted } from 'vue'
import type { Ref } from 'vue'

/** D3 Selection type for a div tooltip */
type TooltipSelection = Selection<HTMLDivElement, unknown, HTMLElement, unknown>

/** Options for showing a tooltip */
interface TooltipShowOptions {
  [key: string]: unknown
}

/** Tooltip content: DOM node/fragment (preferred) or plain text */
export type TooltipContent = Node | string

/** Return type for useD3Tooltip */
export interface D3TooltipReturn {
  show: (_event: MouseEvent, _content: TooltipContent, _options?: TooltipShowOptions) => void
  hide: () => void
  pin: (_event: MouseEvent, _content: TooltipContent) => void
  unpin: () => void
  remove: () => void
  isPinned: Ref<boolean>
}

let nextTooltipId = 0

function mountContent(container: HTMLElement, content: TooltipContent): void {
  if (typeof content === 'string') {
    container.textContent = content
  } else {
    container.replaceChildren(content)
  }
}

/**
 * Create a D3 tooltip composable
 * @returns Tooltip functions: show, hide, pin, unpin, remove, isPinned
 */
export function useD3Tooltip(): D3TooltipReturn {
  const clickEventName = `click.tooltip-close-${++nextTooltipId}`
  let tooltip: TooltipSelection | null = null
  let outsideClickTimer: ReturnType<typeof setTimeout> | null = null
  const isPinned = ref(false)

  const clearOutsideClickTimer = (): void => {
    if (outsideClickTimer !== null) {
      clearTimeout(outsideClickTimer)
      outsideClickTimer = null
    }
  }

  /**
   * Create tooltip element if it doesn't exist
   */
  const ensureTooltip = (): TooltipSelection => {
    if (!tooltip) {
      tooltip = select<HTMLElement, unknown>('body')
        .append<HTMLDivElement>('div')
        .attr('class', 'visualization-tooltip')
        .style('position', 'absolute')
        .style('pointer-events', 'none')
        .style('background', 'var(--popover)')
        .style('color', 'var(--popover-foreground)')
        .style('border', '1px solid var(--border)')
        .style('padding', '0')
        .style('border-radius', '8px')
        .style('font-size', '12px')
        .style('line-height', '1.5')
        .style('z-index', '9999')
        .style('box-shadow', '0 4px 16px color-mix(in oklab, var(--foreground) 20%, transparent)')
        .style('max-width', '350px')
        .style('max-height', '400px')
        .style('opacity', 0)
    }
    return tooltip
  }

  const positionTooltip = (tip: TooltipSelection, event: MouseEvent): void => {
    const tooltipNode = tip.node()
    const rect = tooltipNode?.getBoundingClientRect() ?? new DOMRect()
    let left = event.pageX + 12
    let top = event.pageY - 10

    // Adjust if tooltip would go off screen
    if (left + rect.width > window.innerWidth - 20) {
      left = event.pageX - rect.width - 12
    }
    if (top + rect.height > window.innerHeight + window.scrollY - 20) {
      top = event.pageY - rect.height - 10
    }
    if (top < window.scrollY + 10) {
      top = window.scrollY + 10
    }

    tip.style('left', left + 'px').style('top', top + 'px')
  }

  /**
   * Show tooltip with DOM node or plain text content
   * @param event - Mouse event for positioning
   * @param content - DOM Node or plain text content for tooltip
   * @param _options - Additional options
   */
  const show = (
    event: MouseEvent,
    content: TooltipContent,
    _options: TooltipShowOptions = {}
  ): void => {
    if (isPinned.value) return // Don't update if pinned

    const tip = ensureTooltip()
    const body = document.createElement('div')
    body.style.padding = '10px 14px'
    mountContent(body, content)
    tip.node()?.replaceChildren(body)

    tip.style('pointer-events', 'none').transition().duration(200).style('opacity', 1)

    positionTooltip(tip, event)
  }

  /**
   * Pin tooltip with full content (scrollable, with close button)
   * @param event - Mouse event for positioning
   * @param content - DOM Node or plain text content for tooltip
   */
  const pin = (event: MouseEvent, content: TooltipContent): void => {
    clearOutsideClickTimer()
    select('body').on(clickEventName, null)

    const tip = ensureTooltip()
    isPinned.value = true

    // Build pinned tooltip with close button and scrollable content
    const root = document.createElement('div')
    root.style.position = 'relative'

    const header = document.createElement('div')
    header.style.cssText =
      'display: flex; justify-content: space-between; align-items: center; padding: 8px 12px; border-bottom: 1px solid var(--border); background: var(--muted); border-radius: 8px 8px 0 0;'

    const title = document.createElement('span')
    title.style.cssText = 'font-weight: 600; font-size: 11px; color: var(--muted-foreground);'
    title.textContent = 'VARIANT DETAILS'

    const closeBtn = document.createElement('button')
    closeBtn.type = 'button'
    closeBtn.className = 'tooltip-close-btn'
    closeBtn.setAttribute('aria-label', 'Close tooltip')
    closeBtn.style.cssText =
      'background: none; border: none; cursor: pointer; font-size: 18px; color: var(--muted-foreground); padding: 0 4px; line-height: 1;'
    closeBtn.textContent = '\u00d7'
    closeBtn.addEventListener('click', () => {
      unpin()
    })

    header.append(title, closeBtn)

    const body = document.createElement('div')
    body.style.cssText = 'padding: 10px 14px; max-height: 300px; overflow-y: auto;'
    mountContent(body, content)

    root.append(header, body)
    tip.node()?.replaceChildren(root)

    tip.style('pointer-events', 'auto').transition().duration(200).style('opacity', 1)

    positionTooltip(tip, event)

    // Close on click outside
    outsideClickTimer = setTimeout(() => {
      outsideClickTimer = null
      select('body').on(clickEventName, (e: MouseEvent) => {
        const tooltipEl = tip.node()
        if (tooltipEl && !tooltipEl.contains(e.target as Node)) {
          unpin()
        }
      })
    }, 100)
  }

  /**
   * Unpin and hide tooltip
   */
  const unpin = (): void => {
    clearOutsideClickTimer()
    isPinned.value = false
    select('body').on(clickEventName, null)
    hide()
  }

  /**
   * Hide tooltip with fade animation
   */
  const hide = (): void => {
    if (tooltip && !isPinned.value) {
      tooltip.style('pointer-events', 'none').transition().duration(300).style('opacity', 0)
    }
  }

  /**
   * Remove tooltip from DOM completely
   */
  const remove = (): void => {
    clearOutsideClickTimer()
    isPinned.value = false
    select('body').on(clickEventName, null)
    if (tooltip) {
      tooltip.remove()
      tooltip = null
    }
  }

  // Cleanup on unmount
  onUnmounted(() => {
    remove()
  })

  return {
    show,
    hide,
    pin,
    unpin,
    remove,
    isPinned
  }
}
