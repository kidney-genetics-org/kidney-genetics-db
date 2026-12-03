<template>
  <div>
    <div ref="chartContainer" class="d3-donut-chart text-foreground"></div>
    <!-- Text legend so values are readable without hover, in print and without color -->
    <ul
      class="mt-2 flex flex-wrap justify-center gap-x-4 gap-y-1 text-sm"
      data-testid="donut-legend"
    >
      <li v-for="item in legendItems" :key="item.category" class="flex items-center gap-1.5">
        <span
          class="size-3 shrink-0 rounded-sm border"
          :style="{ backgroundColor: item.color, borderColor: markOutline(item.color) }"
        />
        <component :is="item.icon" v-if="item.icon" class="size-3.5 shrink-0" aria-hidden="true" />
        <span>{{ item.category }}</span>
        <span class="tabular-nums text-muted-foreground">{{ item.value }}</span>
      </li>
    </ul>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { useAppTheme } from '@/composables/useAppTheme'
import { select } from 'd3-selection'
import { pie as d3pie, arc as d3arc } from 'd3-shape'
import { interpolate } from 'd3-interpolate'
import 'd3-transition'
import { markOutline } from './chartMarks'

// Slices without an explicit colour stay neutral; callers pass token colours
const FALLBACK_COLOR = 'var(--muted-foreground)'

const { isDark } = useAppTheme()
const chartContainer = ref(null)
let resizeObserver = null
let tooltip = null

const props = defineProps({
  data: {
    type: Array,
    required: true,
    validator: value => {
      return value.every(
        item =>
          Object.prototype.hasOwnProperty.call(item, 'category') &&
          Object.prototype.hasOwnProperty.call(item, 'gene_count')
      )
    }
  },
  total: {
    type: Number,
    default: null
  },
  average: {
    type: Number,
    default: null
  },
  averageLabel: {
    type: String,
    default: 'Average'
  },
  centerLabel: {
    type: String,
    default: 'Total'
  },
  height: {
    type: Number,
    default: 400
  },
  showTotal: {
    type: Boolean,
    default: true
  },
  valueLabel: {
    type: String,
    default: 'genes'
  },
  valueFormatter: {
    type: Function,
    default: value => Math.round(value)
  },
  isPercentage: {
    type: Boolean,
    default: false
  }
})

// Computed total if not provided
const computedTotal = computed(() => {
  if (props.total !== null) return props.total
  return props.data.reduce((sum, d) => sum + d.gene_count, 0)
})

const fmt = value => (typeof value === 'number' ? value.toLocaleString() : value)

const ariaLabel = computed(
  () =>
    `Donut chart, ${props.centerLabel}: ` +
    legendItems.value.map(item => `${item.category}: ${item.value}`).join('; ')
)

const legendItems = computed(() =>
  props.data.map(d => {
    const pct =
      computedTotal.value > 0 ? ((d.gene_count / computedTotal.value) * 100).toFixed(1) : '0.0'
    return {
      category: d.category,
      color: d.color || FALLBACK_COLOR,
      icon: d.icon,
      value: props.isPercentage
        ? `${props.valueFormatter(d.gene_count)}%`
        : `${props.valueFormatter(d.gene_count)} (${pct}%)`
    }
  })
)

// Animate only when the data changes: a resize (even a scrollbar appearing) redraws in place
const renderChart = (animate = true) => {
  const ms = animate && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 750 : 0
  if (!chartContainer.value || !props.data || props.data.length === 0) {
    return
  }

  // Clear previous chart
  select(chartContainer.value).selectAll('*').remove()

  // Get container dimensions
  const containerWidth = chartContainer.value.clientWidth
  const containerHeight = props.height

  // Validate dimensions
  const minSize = 200
  if (containerWidth < minSize || containerHeight < minSize) {
    window.logService.warn('Container too small for donut chart', {
      containerWidth,
      containerHeight,
      minSize
    })

    // Show message
    const msg = select(chartContainer.value)
      .append('div')
      .style('display', 'flex')
      .style('align-items', 'center')
      .style('justify-content', 'center')
      .style('height', containerHeight + 'px')
      .style('color', 'var(--muted-foreground)')
      .style('text-align', 'center')
      .append('div')
    msg.append('p').text('Container too small for chart')
    msg
      .append('p')
      .style('font-size', '0.875rem')
      .style('margin-top', '8px')
      .text(`Minimum: ${minSize}px × ${minSize}px`)
    return
  }

  // Calculate radius based on smaller dimension
  const width = containerWidth
  const height = containerHeight
  const radius = Math.min(width, height) / 2 - 20 // 20px margin

  // Create SVG
  const svg = select(chartContainer.value)
    .append('svg')
    .attr('width', width)
    .attr('height', height)
    .attr('role', 'img')
    .attr('aria-label', ariaLabel.value)

  // Create main group centered
  const g = svg.append('g').attr('transform', `translate(${width / 2}, ${height / 2})`)

  // Create pie layout
  const pie = d3pie()
    .value(d => d.gene_count)
    .sort(null) // Keep original order
    .padAngle(0.012) // Gaps separate slices; the outline gives each >= 3:1 on the canvas

  // Create arc generator for donut
  const arc = d3arc()
    .innerRadius(radius * 0.6) // Donut hole
    .outerRadius(radius)

  // Create arc generator for hover effect
  const arcHover = d3arc()
    .innerRadius(radius * 0.6)
    .outerRadius(radius + 5) // Slightly larger on hover

  const textColor = 'var(--foreground)'
  const labelColor = 'var(--muted-foreground)'

  // Generate pie data
  const pieData = pie(props.data)

  // Create donut segments
  const paths = g
    .selectAll('path')
    .data(pieData)
    .enter()
    .append('path')
    .attr('d', arc)
    .style('fill', d => d.data.color || FALLBACK_COLOR)
    .style('stroke', d => markOutline(d.data.color || FALLBACK_COLOR))
    .style('stroke-width', 1)
    .on('mouseover', function (event, d) {
      // Highlight segment
      select(this).transition().duration(200).attr('d', arcHover)

      // Show tooltip
      showTooltip(event, d)
    })
    .on('mouseout', function () {
      // Return to normal
      select(this).transition().duration(200).attr('d', arc)

      // Hide tooltip
      hideTooltip()
    })

  // Add smooth entrance animation
  paths
    .transition()
    .duration(ms)
    .attrTween('d', function (d) {
      const interp = interpolate({ startAngle: 0, endAngle: 0 }, d)
      return function (t) {
        return arc(interp(t))
      }
    })

  // Add center text group (only if showTotal is true)
  if (props.showTotal) {
    const centerGroup = g.append('g').attr('text-anchor', 'middle')

    const hasAverage = props.average !== null

    if (props.isPercentage && hasAverage) {
      // Percentage view with gene count: 4-line hierarchical composition
      // Line 1: Large percentage (lower and more centered)
      centerGroup
        .append('text')
        .attr('dy', '-0.8em')
        .style('font-size', '42px')
        .style('font-weight', 'bold')
        .style('fill', textColor)
        .text(`${computedTotal.value}%`)

      // Line 2: Small label for percentage
      centerGroup
        .append('text')
        .attr('dy', '0.5em')
        .style('font-size', '12px')
        .style('font-weight', 'normal')
        .style('fill', labelColor)
        .text(props.centerLabel)

      // Line 3: Gene count (smaller)
      centerGroup
        .append('text')
        .attr('dy', '1.8em')
        .style('font-size', '16px')
        .style('font-weight', '500')
        .style('fill', textColor)
        .text(props.average.toLocaleString())

      // Line 4: Small label for gene count
      centerGroup
        .append('text')
        .attr('dy', '2.8em')
        .style('font-size', '12px')
        .style('font-weight', 'normal')
        .style('fill', labelColor)
        .text(props.averageLabel)
    } else if (hasAverage) {
      // Count view with average: 3-line composition
      centerGroup
        .append('text')
        .attr('dy', '-1.2em')
        .style('font-size', '36px')
        .style('font-weight', 'bold')
        .style('fill', textColor)
        .text(fmt(computedTotal.value))

      centerGroup
        .append('text')
        .attr('dy', '0.3em')
        .style('font-size', '12px')
        .style('font-weight', 'normal')
        .style('fill', labelColor)
        .text(props.centerLabel)

      centerGroup
        .append('text')
        .attr('dy', '2.1em')
        .style('font-size', '14px')
        .style('font-weight', '500')
        .style('fill', labelColor)
        .text(`${props.averageLabel}: ${fmt(props.average)}`)
    } else {
      // Simple 2-line composition: value + label
      centerGroup
        .append('text')
        .attr('dy', '-0.3em')
        .style('font-size', '42px')
        .style('font-weight', 'bold')
        .style('fill', textColor)
        .text(props.isPercentage ? `${computedTotal.value}%` : fmt(computedTotal.value))

      centerGroup
        .append('text')
        .attr('dy', '1.5em')
        .style('font-size', '13px')
        .style('font-weight', 'normal')
        .style('fill', labelColor)
        .text(props.centerLabel)
    }
  }
}

// Tooltip functions
const showTooltip = (event, d) => {
  if (!tooltip) {
    tooltip = select('body')
      .append('div')
      .attr('class', 'chart-tooltip shadow-md')
      .style('position', 'absolute')
      .style('pointer-events', 'none')
      .style('background', 'var(--card)')
      .style('color', 'var(--foreground)')
      .style('border', '1px solid var(--border)')
      .style('padding', '8px 12px')
      .style('border-radius', '4px')
      .style('font-size', '12px')
      .style('line-height', '1.4')
      .style('z-index', '1000')
      .style('opacity', 0)
  }

  tooltip.transition().duration(200).style('opacity', 0.95)

  // Format tooltip content based on whether values are percentages or counts
  let valueDisplay
  if (props.isPercentage) {
    // Values are already percentages - just show them with % sign
    valueDisplay = `${props.valueFormatter(d.data.gene_count)}%`
  } else {
    // Values are counts - show count + calculated percentage
    const percentage =
      computedTotal.value > 0 ? ((d.data.gene_count / computedTotal.value) * 100).toFixed(1) : '0.0'
    valueDisplay = `${props.valueFormatter(d.data.gene_count)} ${props.valueLabel} (${percentage}%)`
  }

  tooltip.text('')
  const content = tooltip.append('div')
  content
    .append('strong')
    .style('display', 'block')
    .style('margin-bottom', '4px')
    .style('font-weight', '600')
    .text(d.data.category)
  content.append('div').text(valueDisplay)

  tooltip.style('left', event.pageX + 10 + 'px').style('top', event.pageY - 28 + 'px')
}

const hideTooltip = () => {
  if (tooltip) {
    tooltip.transition().duration(500).style('opacity', 0)
  }
}

// Setup resize observer
onMounted(() => {
  resizeObserver = new window.ResizeObserver(() => {
    renderChart(false)
  })
  resizeObserver.observe(chartContainer.value)

  nextTick(renderChart)
})

// Cleanup
onUnmounted(() => {
  if (resizeObserver) {
    resizeObserver.disconnect()
  }
  if (tooltip) {
    tooltip.remove()
    tooltip = null
  }
})

// Re-render on data changes
watch(
  () => props.data,
  () => nextTick(renderChart),
  { deep: true }
)
watch(
  () => props.total,
  () => nextTick(renderChart)
)
watch(
  () => props.average,
  () => nextTick(renderChart)
)
watch(
  () => props.averageLabel,
  () => nextTick(renderChart)
)
watch(
  () => props.showTotal,
  () => nextTick(renderChart)
)
watch(
  () => isDark.value,
  () => nextTick(renderChart)
)
</script>

<style scoped>
.d3-donut-chart {
  width: 100%;
  min-height: 400px;
  position: relative;
}

/* Ensure tooltip inherits theme colors */
:deep(.chart-tooltip) {
  background: var(--card);
  color: var(--foreground);
  border-color: var(--border);
}
</style>
