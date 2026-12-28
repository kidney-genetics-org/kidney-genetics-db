<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch, h } from 'vue'
import type { ColumnDef, SortingState, PaginationState } from '@tanstack/vue-table'
import { useTable } from '@tanstack/vue-table'
import {
  Download,
  EyeOff,
  FileJson,
  FileSpreadsheet,
  FilterX,
  Info,
  RefreshCw,
  Search
} from 'lucide-vue-next'
import { toast } from 'vue-sonner'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useMediaQuery } from '@vueuse/core'
import { geneApi, type GeneFilterMeta } from '../api/genes'
import type { Gene } from '@/types/gene'
import { TIER_CONFIG, getScoreExplanation, type TierName } from '@/utils/evidenceTiers'
import { getSourceConfig, sourceDisplayName } from '@/utils/sources'
import { Chip, DataState, OntologyTerm, RenalNeoplasiaChip } from '@/components/shared'
import {
  DataTable,
  DataTableColumnHeader,
  DataTablePagination,
  dataTableFeatures
} from '@/components/ui/data-table'
import type { DataTableFeatures } from '@/components/ui/data-table'
import { Card, CardContent } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { Label } from '@/components/ui/label'
import { Slider } from '@/components/ui/slider'
import { Switch } from '@/components/ui/switch'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { Checkbox } from '@/components/ui/checkbox'
import { Separator } from '@/components/ui/separator'
import { downloadFile, isoDate } from '@/utils/csv'

// Route
const route = useRoute()
const router = useRouter()

// Data
const genes = ref<Gene[]>([])
const loading = ref(true) // true until the first response, so prerender/loading never claim "No genes"
const exporting = ref(false)
const loadError = ref<Error | null>(null)
const totalItems = ref(0)
const page = ref(1)
const itemsPerPage = ref(10)
const search = ref('')
const evidenceScoreRange = ref([0, 100])
const selectedSources = ref<string[]>([])
const selectedTiers = ref<string[]>([])
const evidenceCountRange = ref([1, 7])
const sortOption = ref('score_desc')
const filterMeta = ref<GeneFilterMeta | null>(null)
const hiddenGeneCount = ref(0)
const sortBy = ref([{ key: 'evidence_score', order: 'desc' }])
const showZeroScoreGenes = ref(false)
// Renal-neoplasia genes (#447): all, only or exclude
const neoplasia = ref('all')
const neoplasiaOptions = [
  { title: 'All genes', value: 'all' },
  { title: 'Only renal neoplasia', value: 'only' },
  { title: 'Exclude renal neoplasia', value: 'exclude' }
]

// Track initialization to prevent circular updates
const isInitializing = ref(true)
const isNavigating = ref(false)

// Mobile responsive: hide non-essential columns
const isMobile = useMediaQuery('(max-width: 640px)')
const columnVisibility = ref<Record<string, boolean>>({})

watch(
  isMobile,
  mobile => {
    columnVisibility.value = {
      hgnc_id: !mobile,
      evidence_count: !mobile,
      sources: !mobile
    }
  },
  { immediate: true }
)

// Options
const itemsPerPageOptions = [10, 20, 50, 100]

// Dynamic sources list
const availableSources = ref<{ title: string; value: string }[]>([])

// Available evidence tiers from config
const availableTiers = computed(() => {
  return Object.entries(TIER_CONFIG).map(([key, config]) => ({
    title: config.label,
    value: key,
    color: config.color,
    icon: config.icon
  }))
})

const sortOptions = [
  { title: 'Score (High → Low)', value: 'score_desc' },
  { title: 'Score (Low → High)', value: 'score_asc' },
  { title: 'Tier (Best → Weakest)', value: 'tier_asc' },
  { title: 'Tier (Weakest → Best)', value: 'tier_desc' },
  { title: 'Symbol (A → Z)', value: 'symbol_asc' },
  { title: 'Symbol (Z → A)', value: 'symbol_desc' },
  { title: 'Count (High → Low)', value: 'count_desc' },
  { title: 'Count (Low → High)', value: 'count_asc' }
]

// Score bands of DESIGN.md (>= 50, 35, 20, 10) tint the score with the matching strength step
const SCORE_BANDS: [number, TierName][] = [
  [50, 'comprehensive_support'],
  [35, 'multi_source_support'],
  [20, 'established_support'],
  [10, 'preliminary_evidence']
]
const scoreBand = (score: number): TierName =>
  SCORE_BANDS.find(([min]) => score >= min)?.[1] ?? 'minimal_evidence'

const MAX_SOURCE_CHIPS = 3
const sourceChip = (s: string) =>
  h(Chip, {
    key: s,
    kind: 'neutral',
    label: sourceDisplayName(s),
    tooltip: getSourceConfig(s).description || undefined
  })

const rightHeader = (column: never, title: string) =>
  h('div', { class: 'flex justify-end -mr-3' }, h(DataTableColumnHeader, { column, title }))

// Column definitions
const columns: ColumnDef<DataTableFeatures, Gene>[] = [
  {
    accessorKey: 'approved_symbol',
    header: ({ column }) => h(DataTableColumnHeader, { column, title: 'Gene' }),
    cell: ({ row }) => {
      const symbol = row.getValue('approved_symbol') as string
      const aliases = row.original.aliases as string[] | undefined
      return h('div', { class: 'flex items-center gap-1' }, [
        h(
          RouterLink,
          {
            to: `/genes/${symbol}`,
            class: 'inline-block py-1 text-primary hover:underline font-medium font-mono text-sm'
          },
          () => symbol
        ),
        ...(aliases?.length
          ? [
              h(Tooltip, null, {
                default: () => [
                  h(TooltipTrigger, { asChild: true }, () =>
                    h(
                      'button',
                      {
                        type: 'button',
                        class:
                          'inline-flex size-6 items-center justify-center rounded-sm text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
                        'aria-label': `Aliases of ${symbol}: ${aliases.join(', ')}`
                      },
                      h(Info, { class: 'size-3.5', 'aria-hidden': 'true' })
                    )
                  ),
                  h(TooltipContent, null, () =>
                    h('div', null, [h('strong', null, 'Aliases: '), aliases.join(', ')])
                  )
                ]
              })
            ]
          : [])
      ])
    },
    size: 140
  },
  {
    accessorKey: 'hgnc_id',
    header: ({ column }) => h(DataTableColumnHeader, { column, title: 'HGNC ID' }),
    cell: ({ row }) => {
      const id = row.getValue('hgnc_id') as string | null
      return id
        ? h(OntologyTerm, { id, source: 'HGNC' })
        : h('span', { class: 'text-muted-foreground' }, 'Not available')
    },
    size: 120
  },
  // Score before Tier: on phones the headline number stays in view and the wide tier chip scrolls
  {
    accessorKey: 'evidence_score',
    header: ({ column }) => rightHeader(column as never, 'Score'),
    cell: ({ row }) => {
      const score = row.getValue('evidence_score') as number | null | undefined
      if (score === null || score === undefined) {
        return h('span', { class: 'text-muted-foreground' }, 'Not scored')
      }
      return h(Chip, {
        tier: scoreBand(score),
        label: score.toFixed(1),
        class: 'tabular-nums',
        tooltip: getScoreExplanation(score, row.original.evidence_count, row.original.evidence_tier)
      })
    },
    meta: { class: 'text-right' },
    size: 100
  },
  {
    accessorKey: 'evidence_tier',
    header: ({ column }) => h(DataTableColumnHeader, { column, title: 'Tier' }),
    cell: ({ row }) =>
      h('div', { class: 'flex flex-wrap gap-1' }, [
        h(Chip, { tier: (row.getValue('evidence_tier') as string) ?? null }),
        ...(row.original.renal_neoplasia ? [h(RenalNeoplasiaChip)] : [])
      ]),
    size: 190
  },
  {
    accessorKey: 'evidence_count',
    header: ({ column }) => rightHeader(column as never, 'Sources (n)'),
    cell: ({ row }) =>
      h(
        'span',
        { class: 'tabular-nums text-foreground' },
        String(row.getValue('evidence_count') ?? 0)
      ),
    meta: { class: 'text-right' },
    size: 110
  },
  {
    accessorKey: 'sources',
    header: 'Sources',
    cell: ({ row }) => {
      const sources = (row.getValue('sources') as string[]) || []
      const hidden = sources.slice(MAX_SOURCE_CHIPS)
      return h('div', { class: 'flex flex-wrap gap-1' }, [
        ...sources.slice(0, MAX_SOURCE_CHIPS).map(sourceChip),
        ...(hidden.length
          ? [
              h(Chip, {
                kind: 'neutral',
                label: `+${hidden.length}`,
                class: 'tabular-nums',
                'aria-label': `${hidden.length} more sources: ${hidden.map(sourceDisplayName).join(', ')}`,
                tooltip: hidden.map(sourceDisplayName).join(', ')
              })
            ]
          : [])
      ])
    },
    enableSorting: false,
    size: 260
  }
]

// Computed
const hasActiveFilters = computed(() => {
  return (
    search.value ||
    evidenceScoreRange.value[0] > 0 ||
    evidenceScoreRange.value[1] < 100 ||
    evidenceCountRange.value[0] > 1 ||
    evidenceCountRange.value[1] < (filterMeta.value?.evidence_count?.max || 7) ||
    selectedSources.value.length > 0 ||
    selectedTiers.value.length > 0 ||
    neoplasia.value !== 'all' ||
    showZeroScoreGenes.value
  )
})

// TanStack Table setup (server-side)
const table = useTable({
  features: dataTableFeatures,
  get data() {
    return genes.value
  },
  columns,
  manualPagination: true,
  manualSorting: true,
  get rowCount() {
    return totalItems.value
  },
  state: {
    get pagination(): PaginationState {
      return { pageIndex: page.value - 1, pageSize: itemsPerPage.value }
    },
    get sorting(): SortingState {
      return sortBy.value.map(s => ({
        id: s.key,
        desc: s.order === 'desc'
      }))
    },
    get columnVisibility() {
      return columnVisibility.value
    }
  },
  onPaginationChange: updater => {
    if (isInitializing.value || isNavigating.value) return
    const current = { pageIndex: page.value - 1, pageSize: itemsPerPage.value }
    const newState = typeof updater === 'function' ? updater(current) : updater
    page.value = newState.pageIndex + 1
    itemsPerPage.value = newState.pageSize
    updateUrl()
    loadGenes()
  },
  onSortingChange: updater => {
    if (isInitializing.value || isNavigating.value) return
    const current = sortBy.value.map(s => ({ id: s.key, desc: s.order === 'desc' }))
    const newState = typeof updater === 'function' ? updater(current) : updater
    sortBy.value = newState.map(s => ({ key: s.id, order: s.desc ? 'desc' : 'asc' }))
    updateUrl()
    loadGenes()
  },
  onColumnVisibilityChange: (updater: unknown) => {
    columnVisibility.value =
      typeof updater === 'function'
        ? updater(columnVisibility.value)
        : (updater as Record<string, boolean>)
  }
})

// Parse URL parameters and apply to component state (resetting absent params to defaults)
const parseUrlParams = () => {
  const query = route.query
  const defaultMaxCount = filterMeta.value?.evidence_count?.max || 7

  const parsedPage = query.page ? parseInt(query.page as string) : NaN
  page.value = !isNaN(parsedPage) && parsedPage > 0 ? parsedPage : 1

  const parsedPerPage = query.per_page ? parseInt(query.per_page as string) : NaN
  itemsPerPage.value =
    !isNaN(parsedPerPage) && itemsPerPageOptions.includes(parsedPerPage) ? parsedPerPage : 10

  search.value = (query.search as string) || ''

  if (query.sort_by && query.sort_order) {
    sortBy.value = [{ key: query.sort_by as string, order: query.sort_order as string }]
    const sortMap: Record<string, string> = {
      evidence_score_desc: 'score_desc',
      evidence_score_asc: 'score_asc',
      evidence_tier_asc: 'tier_asc',
      evidence_tier_desc: 'tier_desc',
      approved_symbol_asc: 'symbol_asc',
      approved_symbol_desc: 'symbol_desc',
      evidence_count_desc: 'count_desc',
      evidence_count_asc: 'count_asc'
    }
    sortOption.value = sortMap[`${query.sort_by}_${query.sort_order}`] || 'score_desc'
  } else {
    sortBy.value = [{ key: 'evidence_score', order: 'desc' }]
    sortOption.value = 'score_desc'
  }

  const parsedMinScore = query.min_score ? parseInt(query.min_score as string) : NaN
  const parsedMaxScore = query.max_score ? parseInt(query.max_score as string) : NaN
  evidenceScoreRange.value = [
    !isNaN(parsedMinScore) ? parsedMinScore : 0,
    !isNaN(parsedMaxScore) ? parsedMaxScore : 100
  ]

  const parsedMinCount = query.min_count ? parseInt(query.min_count as string) : NaN
  const parsedMaxCount = query.max_count ? parseInt(query.max_count as string) : NaN
  evidenceCountRange.value = [
    !isNaN(parsedMinCount) ? parsedMinCount : 1,
    !isNaN(parsedMaxCount) ? parsedMaxCount : defaultMaxCount
  ]

  selectedSources.value = query.source ? [query.source as string] : []

  selectedTiers.value = query.tier
    ? (query.tier as string)
        .split(',')
        .map(t => t.trim())
        .filter(t => t)
    : []

  neoplasia.value =
    query.neoplasia === 'only' || query.neoplasia === 'exclude' ? query.neoplasia : 'all'

  showZeroScoreGenes.value = query.show_zero_scores === 'true'
}

// Update URL with current state. Filters changed during the first load reach the URL after it.
let urlSyncPending = false
const updateUrl = () => {
  if (isInitializing.value) {
    urlSyncPending = true
    return
  }

  const query: Record<string, string | number> = {}

  if (page.value !== 1) query.page = page.value
  if (itemsPerPage.value !== 10) query.per_page = itemsPerPage.value
  if (search.value) query.search = search.value

  if (sortBy.value.length > 0) {
    query.sort_by = sortBy.value[0].key
    query.sort_order = sortBy.value[0].order
  }

  if (evidenceScoreRange.value[0] > 0) query.min_score = evidenceScoreRange.value[0]
  if (evidenceScoreRange.value[1] < 100) query.max_score = evidenceScoreRange.value[1]
  if (evidenceCountRange.value[0] > 1) query.min_count = evidenceCountRange.value[0]
  if (evidenceCountRange.value[1] < (filterMeta.value?.evidence_count?.max || 7)) {
    query.max_count = evidenceCountRange.value[1]
  }
  if (selectedSources.value.length > 0) query.source = selectedSources.value[0]
  if (selectedTiers.value.length > 0) query.tier = selectedTiers.value.join(',')
  if (showZeroScoreGenes.value) query.show_zero_scores = 'true'
  if (neoplasia.value !== 'all') query.neoplasia = neoplasia.value

  router.replace({ query })
}

// Methods
// A load requested while another runs is queued so the latest state always wins
let activeRequest = ''
let reloadQueued = false

const currentFilterParams = () => ({
  search: search.value,
  minScore: evidenceScoreRange.value[0],
  maxScore: evidenceScoreRange.value[1],
  minCount: evidenceCountRange.value[0],
  maxCount:
    evidenceCountRange.value[1] < (filterMeta.value?.evidence_count?.max || 7)
      ? evidenceCountRange.value[1]
      : null,
  source: selectedSources.value.length > 0 ? selectedSources.value[0] : null,
  tiers: selectedTiers.value.length > 0 ? selectedTiers.value : null,
  sortBy: sortBy.value?.[0]?.key || 'evidence_score',
  sortDesc: sortBy.value?.[0]?.order === 'desc',
  hideZeroScores: !showZeroScoreGenes.value,
  renalNeoplasia: neoplasia.value === 'all' ? null : neoplasia.value === 'only'
})

const exportGenes = async (format: 'csv' | 'json'): Promise<void> => {
  if (exporting.value) return
  exporting.value = true
  try {
    const blob = await geneApi.exportGenes(currentFilterParams(), format)
    const mime = format === 'json' ? 'application/json' : 'text/csv;charset=utf-8'
    downloadFile(blob, `kidney-genetics-genes-${isoDate()}.${format}`, mime)
  } catch (error) {
    window.logService.error('Error exporting genes:', error)
    toast.error('Could not export genes.')
  } finally {
    exporting.value = false
  }
}

const loadGenes = async (): Promise<void> => {
  const params = {
    page: page.value,
    perPage: itemsPerPage.value,
    ...currentFilterParams()
  }
  const requestKey = JSON.stringify(params)
  if (activeRequest) {
    if (requestKey !== activeRequest) reloadQueued = true
    return
  }

  loading.value = true
  loadError.value = null
  activeRequest = requestKey
  try {
    const response = await geneApi.getGenes(params)
    if (reloadQueued) return // superseded: never show rows for an outdated query

    genes.value = response.items
    totalItems.value = response.total

    hiddenGeneCount.value = response.meta.hidden_zero_scores ?? 0

    if (response.meta.filters) {
      const hadFilterMeta = !!filterMeta.value
      filterMeta.value = response.meta.filters

      if (response.meta.filters.available_sources) {
        availableSources.value = response.meta.filters.available_sources.map((source: string) => ({
          title: sourceDisplayName(source),
          value: source
        }))
      }

      if (!hadFilterMeta && !route.query.max_count && response.meta.filters.evidence_count?.max) {
        evidenceCountRange.value = [
          evidenceCountRange.value[0],
          response.meta.filters.evidence_count.max
        ]
      }
    }
  } catch (error) {
    if (reloadQueued) return
    window.logService.error('Error loading genes:', error)
    genes.value = []
    totalItems.value = 0
    loadError.value = new Error("Couldn't load genes from the server.")
  } finally {
    loading.value = false
    activeRequest = ''
    if (reloadQueued) {
      reloadQueued = false
      await loadGenes()
    }
  }
}

// Event handlers
const applySorting = (value: unknown) => {
  sortOption.value = String(value)
  const [field, order] = sortOption.value.split('_')
  const fieldMap: Record<string, string> = {
    score: 'evidence_score',
    symbol: 'approved_symbol',
    count: 'evidence_count',
    tier: 'evidence_tier'
  }
  sortBy.value = [{ key: fieldMap[field], order }]
  updateUrl()
  loadGenes()
}

const applyNeoplasia = (value: unknown) => {
  neoplasia.value = String(value)
  page.value = 1
  updateUrl()
  loadGenes()
}

const toggleZeroScore = (val: boolean) => {
  showZeroScoreGenes.value = val
  page.value = 1
  updateUrl()
  loadGenes()
}

let searchTimeout: ReturnType<typeof setTimeout> | undefined
let navigationTimeout: ReturnType<typeof setTimeout> | undefined
const debouncedSearch = () => {
  clearTimeout(searchTimeout)
  searchTimeout = setTimeout(() => {
    page.value = 1
    updateUrl()
    loadGenes()
  }, 300)
}

const clearAllFilters = () => {
  search.value = ''
  evidenceScoreRange.value = [0, 100]
  evidenceCountRange.value = [1, filterMeta.value?.evidence_count?.max || 7]
  selectedSources.value = []
  selectedTiers.value = []
  neoplasia.value = 'all'
  sortOption.value = 'score_desc'
  sortBy.value = [{ key: 'evidence_score', order: 'desc' }]
  showZeroScoreGenes.value = false
  page.value = 1
  updateUrl()
  loadGenes()
}

const refreshData = () => {
  loadGenes()
}

const clearSources = () => {
  selectedSources.value = []
  page.value = 1
  updateUrl()
  loadGenes()
}

const clearTiers = () => {
  selectedTiers.value = []
  page.value = 1
  updateUrl()
  loadGenes()
}

// Source toggle helper (single-select, matching backend's single filter[source] parameter)
const toggleSource = (source: string) => {
  selectedSources.value = selectedSources.value[0] === source ? [] : [source]
  page.value = 1
  updateUrl()
  loadGenes()
}

const toggleTier = (tier: string) => {
  const idx = selectedTiers.value.indexOf(tier)
  if (idx >= 0) {
    selectedTiers.value = selectedTiers.value.filter(t => t !== tier)
  } else {
    selectedTiers.value = [...selectedTiers.value, tier]
  }
  page.value = 1
  updateUrl()
  loadGenes()
}

// Watch for route changes
watch(
  () => route.query,
  (newQuery, oldQuery) => {
    if (!isInitializing.value && JSON.stringify(newQuery) !== JSON.stringify(oldQuery)) {
      isNavigating.value = true
      parseUrlParams()
      loadGenes().then(() => {
        clearTimeout(navigationTimeout)
        navigationTimeout = setTimeout(() => {
          isNavigating.value = false
        }, 100)
      })
    }
  },
  { deep: true }
)

// Lifecycle
onMounted(async () => {
  isInitializing.value = true
  parseUrlParams()
  await loadGenes()
  await new Promise(resolve => setTimeout(resolve, 100))
  isInitializing.value = false
  if (urlSyncPending) updateUrl()
})

onUnmounted(() => {
  urlSyncPending = false // a first load ending now must not write to the next page's URL
  clearTimeout(searchTimeout)
  clearTimeout(navigationTimeout)
})
</script>

<template>
  <div class="space-y-3">
    <!-- Search & Filter Bar -->
    <Card class="gap-0 py-0">
      <CardContent class="py-3 px-4">
        <!-- Row 1: Search + Sort + Action buttons -->
        <div class="flex flex-col sm:flex-row gap-2">
          <div class="relative flex-1">
            <Search
              :size="16"
              aria-hidden="true"
              class="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted-foreground"
            />
            <Input
              v-model="search"
              type="search"
              aria-label="Search genes by symbol or HGNC ID"
              placeholder="Gene symbol or HGNC ID, e.g. PKD1"
              class="pl-9 h-9"
              @input="debouncedSearch"
            />
          </div>
          <div class="flex flex-wrap gap-2">
            <Select :model-value="sortOption" @update:model-value="applySorting">
              <SelectTrigger aria-label="Sort by" class="w-[180px] h-9">
                <SelectValue placeholder="Sort by..." />
              </SelectTrigger>
              <SelectContent>
                <SelectItem v-for="opt in sortOptions" :key="opt.value" :value="opt.value">
                  {{ opt.title }}
                </SelectItem>
              </SelectContent>
            </Select>

            <!-- Source Filter -->
            <Popover>
              <PopoverTrigger as-child>
                <Button variant="outline" size="sm" class="h-9">
                  Sources
                  <Badge
                    v-if="selectedSources.length"
                    variant="secondary"
                    class="ml-1 rounded-sm px-1 text-xs"
                  >
                    {{ selectedSources.length }}
                  </Badge>
                </Button>
              </PopoverTrigger>
              <PopoverContent class="w-[200px] p-3" align="start">
                <div class="space-y-2">
                  <p class="text-sm font-medium">Filter by source</p>
                  <Separator />
                  <div
                    v-for="source in availableSources"
                    :key="source.value"
                    class="flex items-center gap-2"
                  >
                    <Checkbox
                      :id="`source-${source.value}`"
                      :model-value="selectedSources.includes(source.value)"
                      @update:model-value="toggleSource(source.value)"
                    />
                    <Label :for="`source-${source.value}`" class="text-sm">
                      {{ source.title }}
                    </Label>
                  </div>
                  <Button
                    v-if="selectedSources.length > 0"
                    variant="ghost"
                    size="sm"
                    class="w-full"
                    @click="clearSources"
                  >
                    Clear
                  </Button>
                </div>
              </PopoverContent>
            </Popover>

            <!-- Tier Filter -->
            <Popover>
              <PopoverTrigger as-child>
                <Button variant="outline" size="sm" class="h-9">
                  Tiers
                  <Badge
                    v-if="selectedTiers.length"
                    variant="secondary"
                    class="ml-1 rounded-sm px-1 text-xs"
                  >
                    {{ selectedTiers.length }}
                  </Badge>
                </Button>
              </PopoverTrigger>
              <PopoverContent class="w-[250px] p-3" align="start">
                <div class="space-y-2">
                  <p class="text-sm font-medium">Filter by tier</p>
                  <Separator />
                  <div
                    v-for="tier in availableTiers"
                    :key="tier.value"
                    class="flex items-center gap-2"
                  >
                    <Checkbox
                      :id="`tier-${tier.value}`"
                      :model-value="selectedTiers.includes(tier.value)"
                      @update:model-value="toggleTier(tier.value)"
                    />
                    <Label :for="`tier-${tier.value}`" class="text-sm">
                      <component
                        :is="tier.icon"
                        class="size-3.5 shrink-0"
                        :style="{ color: tier.color }"
                        aria-hidden="true"
                      />
                      {{ tier.title }}
                    </Label>
                  </div>
                  <Button
                    v-if="selectedTiers.length > 0"
                    variant="ghost"
                    size="sm"
                    class="w-full"
                    @click="clearTiers"
                  >
                    Clear
                  </Button>
                </div>
              </PopoverContent>
            </Popover>

            <Select :model-value="neoplasia" @update:model-value="applyNeoplasia">
              <SelectTrigger aria-label="Renal neoplasia genes" class="w-[200px] h-9">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem v-for="opt in neoplasiaOptions" :key="opt.value" :value="opt.value">
                  {{ opt.title }}
                </SelectItem>
              </SelectContent>
            </Select>

            <Button
              variant="outline"
              size="icon-sm"
              class="h-9 w-9"
              :disabled="!hasActiveFilters"
              aria-label="Clear all filters"
              @click="clearAllFilters"
            >
              <FilterX class="h-4 w-4" />
            </Button>
            <Button
              variant="outline"
              size="icon-sm"
              class="h-9 w-9"
              aria-label="Refresh data"
              @click="refreshData"
            >
              <RefreshCw class="h-4 w-4" :class="{ 'animate-spin': loading }" />
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger as-child>
                <Button
                  variant="outline"
                  size="sm"
                  class="h-9"
                  :disabled="totalItems === 0 || loading || exporting"
                  aria-label="Export genes"
                >
                  <Download class="h-4 w-4" aria-hidden="true" />
                  <span class="hidden sm:inline">Export</span>
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem @click="exportGenes('csv')">
                  <FileSpreadsheet aria-hidden="true" />
                  Export as CSV
                </DropdownMenuItem>
                <DropdownMenuItem @click="exportGenes('json')">
                  <FileJson aria-hidden="true" />
                  Export as JSON
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </div>

        <!-- Row 2: Sliders + Zero-score toggle (compact) -->
        <div class="flex flex-col md:flex-row items-start md:items-center gap-x-6 gap-y-2 mt-2">
          <div
            role="group"
            aria-labelledby="score-range-label"
            class="flex items-center gap-2 min-w-[200px] flex-1 w-full md:w-auto"
          >
            <Label id="score-range-label" class="text-xs whitespace-nowrap">Evidence score</Label>
            <Slider
              v-model="evidenceScoreRange"
              :min="0"
              :max="100"
              :step="1"
              class="flex-1"
              @update:model-value="debouncedSearch"
            />
            <span
              class="w-14 text-right text-xs text-muted-foreground tabular-nums whitespace-nowrap"
            >
              {{ evidenceScoreRange[0] }}–{{ evidenceScoreRange[1] }}
            </span>
          </div>

          <div
            role="group"
            aria-labelledby="count-range-label"
            class="flex items-center gap-2 min-w-[180px] flex-1 w-full md:w-auto"
          >
            <Label id="count-range-label" class="text-xs whitespace-nowrap">Sources (n)</Label>
            <Slider
              v-model="evidenceCountRange"
              :min="1"
              :max="filterMeta?.evidence_count?.max || 7"
              :step="1"
              class="flex-1"
              @update:model-value="debouncedSearch"
            />
            <span
              class="w-14 text-right text-xs text-muted-foreground tabular-nums whitespace-nowrap"
            >
              {{ evidenceCountRange[0] }}–{{ evidenceCountRange[1] }}
            </span>
          </div>

          <div class="flex items-center gap-2">
            <Switch
              id="zero-score"
              :model-value="showZeroScoreGenes"
              @update:model-value="toggleZeroScore"
            />
            <Label for="zero-score" class="text-xs whitespace-nowrap">
              Include genes with score 0
            </Label>
            <Chip
              v-if="!showZeroScoreGenes && hiddenGeneCount > 0"
              kind="neutral"
              :icon="EyeOff"
              class="tabular-nums"
              :label="hiddenGeneCount.toLocaleString()"
              :tooltip="`${hiddenGeneCount.toLocaleString()} genes with score 0 are hidden`"
            />
          </div>
        </div>
      </CardContent>
    </Card>

    <!-- Data Table: skeleton rows while the first page loads; error and empty via DataState -->
    <DataState
      :error="loadError"
      error-title="Could not load genes"
      :empty="!loading && genes.length === 0"
      @retry="loadGenes"
    >
      <template #empty>
        <Search class="size-6 text-muted-foreground" aria-hidden="true" />
        <p class="font-medium">No genes found</p>
        <p class="text-sm text-muted-foreground">
          {{ search ? `No genes match "${search}".` : 'No genes match these filters.' }}
        </p>
        <Button v-if="hasActiveFilters" variant="outline" size="sm" @click="clearAllFilters">
          Clear filters
        </Button>
      </template>
      <Card class="min-w-0 gap-0 py-2">
        <!-- Kept in the DOM while loading so the table does not shift; visibility:hidden keeps it out of tab order and the a11y tree -->
        <DataTablePagination
          :class="{ invisible: genes.length === 0 }"
          :table="table"
          :page-size-options="itemsPerPageOptions"
          noun="gene"
        />
        <DataTable
          :table="table"
          :loading="loading"
          :skeleton-rows="itemsPerPage"
          loading-text="Loading genes…"
        />
      </Card>
    </DataState>
  </div>
</template>
