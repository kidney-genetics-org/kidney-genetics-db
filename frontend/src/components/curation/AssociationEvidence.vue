<script setup lang="ts">
/** Collapsible viewer for full Gene Curator structured evidence rows and score trace. */
import { computed, ref } from 'vue'
import {
  ChevronDown,
  ChevronRight,
  ExternalLink,
  MessageSquarePlus,
  TriangleAlert
} from 'lucide-vue-next'
import { isPublicUrl, type Association } from '@/api/curation'
import { Chip, OntologyTerm } from '@/components/shared'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow
} from '@/components/ui/table'

const props = withDefaults(
  defineProps<{
    record: Pick<Association, 'evidence_data' | 'external_url' | 'citations'> & { id?: number }
    defaultOpen?: boolean
    commentable?: boolean
  }>(),
  { defaultOpen: false, commentable: false }
)

const evidenceRowsId = computed(() =>
  props.record.id != null ? `evidence-rows-${props.record.id}` : 'evidence-rows'
)
const lumpingSplittingId = computed(() =>
  props.record.id != null ? `lumping-splitting-${props.record.id}` : 'lumping-splitting'
)

const emit = defineEmits<{
  'anchor-comment': [anchorPath: string]
}>()

const open = ref(props.defaultOpen)

interface EvidenceSection {
  key: string
  title: string
  rows: Array<Record<string, unknown>>
  columns: string[]
}

const KNOWN_SECTIONS: ReadonlyArray<[string[], string]> = [
  [['genetic', 'probands'], 'Genetic evidence — Probands'],
  [['genetic', 'segregation'], 'Genetic evidence — Segregation'],
  [['genetic', 'cohort'], 'Genetic evidence — Cohort / Case-control'],
  [['association', 'studies'], 'Association studies'],
  [['experimental', 'models'], 'Experimental evidence — Models'],
  [['experimental', 'functional'], 'Experimental evidence — Functional'],
  [['contradictory_evidence'], 'Contradictory evidence']
]

const SKIP_COLS = new Set([
  'id',
  'row_id',
  'alleles',
  'added_by',
  'added_at',
  'changed_by',
  'changed_at',
  'record_sha256'
])

const DEFAULT_VISIBLE_ROWS = 5
const expandedSections = ref<Record<string, boolean>>({})

function isSectionExpanded(key: string): boolean {
  return Boolean(expandedSections.value[key])
}

function toggleSectionRows(key: string): void {
  expandedSections.value = {
    ...expandedSections.value,
    [key]: !expandedSections.value[key]
  }
}

function visibleRows(sec: EvidenceSection): Array<Record<string, unknown>> {
  if (sec.rows.length <= DEFAULT_VISIBLE_ROWS + 1 || isSectionExpanded(sec.key)) {
    return sec.rows
  }
  return sec.rows.slice(0, DEFAULT_VISIBLE_ROWS)
}

function isProbandSection(sec: EvidenceSection): boolean {
  return (
    sec.key === 'genetic.probands' && sec.rows.some(r => 'proband_label' in r || 'variant' in r)
  )
}

function probandMetaTags(row: Record<string, unknown>): string[] {
  const tags: string[] = []
  if (row.zygosity) tags.push(String(row.zygosity).replaceAll('_', ' '))
  if (row.variant_class) tags.push(String(row.variant_class).replaceAll('_', ' '))
  if (
    row.de_novo &&
    String(row.de_novo).toLowerCase() !== 'no' &&
    String(row.de_novo).toLowerCase() !== 'unknown'
  ) {
    tags.push(`de novo: ${String(row.de_novo).replaceAll('_', ' ')}`)
  }
  if (row.population) tags.push(String(row.population))
  if (row.af_checked === true) {
    const af =
      row.allele_frequency != null && row.allele_frequency !== ''
        ? ` (${row.allele_frequency})`
        : ''
    tags.push(`AF checked${af}`)
  } else if (row.af_checked === false) {
    tags.push('AF unchecked')
  }
  if (row.variant_source) tags.push(String(row.variant_source).replaceAll('_', ' '))
  return tags
}

const PREFERRED_COL_ORDER = [
  'proband_label',
  'study_label',
  'family_label',
  'organism',
  'assay',
  'subtype',
  'variant',
  'zygosity',
  'variant_source',
  'mechanism_fit',
  'odds_ratio',
  'p_value',
  'lod_score',
  'direction',
  'pmid',
  'evidence_quote',
  'sources'
]

const TRAILING_COL_ORDER = ['points', 'score']

const NUMERIC_COLS = new Set(['points', 'score', 'odds_ratio', 'p_value', 'lod_score'])

function humanize(key: string): string {
  const map: Record<string, string> = {
    pmid: 'PMID',
    p_value: 'P-value',
    odds_ratio: 'Odds ratio',
    lod_score: 'LOD score',
    proband_label: 'Proband',
    study_label: 'Study',
    family_label: 'Family',
    evidence_quote: 'Evidence quote',
    variant_source: 'Variant source',
    mechanism_fit: 'Mechanism fit'
  }
  if (map[key]) return map[key]
  const spaced = key.replaceAll('_', ' ')
  return spaced.charAt(0).toUpperCase() + spaced.slice(1)
}

function getNested(obj: Record<string, unknown>, path: string[]): unknown {
  let cur: unknown = obj
  for (const part of path) {
    if (!cur || typeof cur !== 'object' || Array.isArray(cur)) return undefined
    cur = (cur as Record<string, unknown>)[part]
  }
  return cur
}

function rowList(val: unknown): Array<Record<string, unknown>> {
  if (!Array.isArray(val)) return []
  return val.filter((x): x is Record<string, unknown> => Boolean(x && typeof x === 'object'))
}

function columnsFor(rows: Array<Record<string, unknown>>): string[] {
  const keys = new Set<string>()
  for (const r of rows) {
    for (const [k, v] of Object.entries(r)) {
      if (!SKIP_COLS.has(k) && v !== null && v !== undefined && v !== '') keys.add(k)
    }
  }
  const rank = (k: string) => {
    const trailingIdx = TRAILING_COL_ORDER.indexOf(k)
    if (trailingIdx !== -1) return 1000 + trailingIdx
    const idx = PREFERRED_COL_ORDER.indexOf(k)
    return idx === -1 ? 999 : idx
  }
  return [...keys].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
}

const data = computed(() => props.record.evidence_data ?? null)

const sections = computed<EvidenceSection[]>(() => {
  const d = data.value
  if (!d) return []
  const out: EvidenceSection[] = []
  const seenPaths = new Set<string>()

  for (const [path, title] of KNOWN_SECTIONS) {
    const rows = rowList(getNested(d, path))
    if (rows.length) {
      const key = path.join('.')
      seenPaths.add(key)
      out.push({ key, title, rows, columns: columnsFor(rows) })
    }
  }

  // Catch any additive methodology sections not in KNOWN_SECTIONS
  const RESERVED = new Set([
    'lumping_splitting',
    'score_trace',
    'evidence_lines',
    'replicated_over_time',
    'meets_very_strong',
    'reported_not_scored',
    'context_notes',
    'reviewer_flags'
  ])
  for (const [topKey, topVal] of Object.entries(d)) {
    if (RESERVED.has(topKey)) continue
    if (Array.isArray(topVal) && !seenPaths.has(topKey)) {
      const rows = rowList(topVal)
      if (rows.length) {
        out.push({ key: topKey, title: humanize(topKey), rows, columns: columnsFor(rows) })
      }
    } else if (topVal && typeof topVal === 'object') {
      for (const [subKey, subVal] of Object.entries(topVal as Record<string, unknown>)) {
        const key = `${topKey}.${subKey}`
        if (seenPaths.has(key) || !Array.isArray(subVal)) continue
        const rows = rowList(subVal)
        if (rows.length) {
          out.push({
            key,
            title: `${humanize(topKey)} — ${humanize(subKey)}`,
            rows,
            columns: columnsFor(rows)
          })
        }
      }
    }
  }
  return out
})

const totalRows = computed(() => sections.value.reduce((acc, s) => acc + s.rows.length, 0))

interface TraceRow {
  section: string
  label: string
  count: number | null
  points: number | null
  rawPoints: number | null
  cap: number | null
}

const traceRows = computed<TraceRow[]>(() => {
  const trace = (data.value?.score_trace as Record<string, unknown> | undefined)?.trace as
    Record<string, unknown> | undefined
  const rawSections = Array.isArray(trace?.sections) ? trace.sections : []
  const out: TraceRow[] = []
  for (const sec of rawSections) {
    if (!sec || typeof sec !== 'object') continue
    const sObj = sec as Record<string, unknown>
    const secName = String(sObj.name ?? sObj.label ?? sObj.key ?? sObj.id ?? '')
    const categories = Array.isArray(sObj.categories) ? sObj.categories : []
    for (const cat of categories) {
      if (!cat || typeof cat !== 'object') continue
      const cObj = cat as Record<string, unknown>
      const catCap = typeof cObj.cap === 'number' ? cObj.cap : null
      const catScore = typeof cObj.score === 'number' ? cObj.score : null
      const catRaw = typeof cObj.raw === 'number' ? cObj.raw : null
      const types = Array.isArray(cObj.types) ? cObj.types : []
      for (const t of types) {
        if (!t || typeof t !== 'object') continue
        const tObj = t as Record<string, unknown>
        const count =
          typeof tObj.count === 'number'
            ? tObj.count
            : typeof tObj.items === 'number'
              ? tObj.items
              : null
        const rawTypePts =
          typeof tObj.points === 'number'
            ? tObj.points
            : typeof tObj.score === 'number'
              ? tObj.score
              : null
        const cappedPts = types.length === 1 && catScore !== null ? catScore : rawTypePts
        out.push({
          section: humanize(secName),
          label: humanize(String(tObj.name ?? tObj.path ?? cObj.name ?? cObj.key ?? '')),
          count,
          points: cappedPts,
          rawPoints: types.length === 1 && catRaw !== null ? catRaw : rawTypePts,
          cap: types.length === 1 ? catCap : null
        })
      }
    }
  }
  return out
})

function humanizeWarning(raw: string): string {
  const match = /^review_flags\.([a-z0-9_]+):\s*(.*)$/i.exec(raw.trim())
  if (!match) return raw
  const label = humanize(match[1] ?? '')
  return `${label}: ${match[2] ?? ''}`
}

const scoreWarnings = computed<string[]>(() => {
  const w = (data.value?.score_trace as Record<string, unknown> | undefined)?.warnings
  return Array.isArray(w) ? w.map(x => humanizeWarning(String(x))).filter(Boolean) : []
})

const notes = computed(() => {
  const d = data.value
  if (!d) return []
  return [
    { label: 'Reported, not scored', value: d.reported_not_scored },
    { label: 'Context notes', value: d.context_notes },
    { label: 'Reviewer flags', value: d.reviewer_flags }
  ].filter((n): n is { label: string; value: string } => typeof n.value === 'string' && !!n.value)
})

interface LumpingSplittingInfo {
  applicable: boolean | null
  decision: string | null
  rationale: string | null
  replacedMondoIds: string[]
  precurationUrl: string | null
}

const lumpingSplitting = computed<LumpingSplittingInfo | null>(() => {
  const raw = data.value?.lumping_splitting
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const obj = raw as Record<string, unknown>
  const applicable = typeof obj.applicable === 'boolean' ? obj.applicable : null
  const decision =
    typeof obj.decision === 'string' && obj.decision.trim()
      ? obj.decision.trim().toLowerCase()
      : null
  const rationale =
    typeof obj.rationale === 'string' && obj.rationale.trim() ? obj.rationale.trim() : null
  const replacedMondoIds = Array.isArray(obj.replaced_mondo_ids)
    ? obj.replaced_mondo_ids.map(x => String(x).trim()).filter(Boolean)
    : []
  const precurationUrl =
    typeof obj.precuration_url === 'string' && isPublicUrl(obj.precuration_url)
      ? obj.precuration_url
      : null
  if (
    applicable === null &&
    decision === null &&
    rationale === null &&
    replacedMondoIds.length === 0 &&
    precurationUrl === null
  ) {
    return null
  }
  return { applicable, decision, rationale, replacedMondoIds, precurationUrl }
})

const lumpingDecisionChip = computed<{ label: string; status?: 'warning' }>(() => {
  const ls = lumpingSplitting.value
  if (!ls) return { label: 'Not recorded' }
  if (ls.decision === 'lump') return { label: 'Lump' }
  if (ls.decision === 'split') return { label: 'Split' }
  if (ls.decision === 'undecided') return { label: 'Undecided', status: 'warning' }
  if (ls.decision) return { label: humanize(ls.decision) }
  if (ls.applicable === false) return { label: 'Not applicable (single entity)' }
  return { label: 'Applicable' }
})

const hasEvidence = computed(
  () =>
    lumpingSplitting.value !== null ||
    sections.value.length > 0 ||
    traceRows.value.length > 0 ||
    notes.value.length > 0 ||
    scoreWarnings.value.length > 0 ||
    Boolean(data.value?.replicated_over_time) ||
    Boolean(data.value?.meets_very_strong)
)

const geneCuratorUrl = computed(() =>
  isPublicUrl(props.record.external_url) ? props.record.external_url : null
)

function normalizePmid(val: unknown): string {
  const s = String(val ?? '').trim()
  return s.toUpperCase().startsWith('PMID:') ? s : `PMID:${s}`
}

function directionStatus(val: unknown): 'approved' | 'warning' | 'neutral' {
  const k = String(val ?? '').toLowerCase()
  if (k === 'supports') return 'approved'
  if (k === 'disputes') return 'warning'
  return 'neutral'
}

interface SourceEntry {
  label: string
  url: string | null
  pmid: string | null
}

function parseSources(val: unknown): SourceEntry[] {
  if (!Array.isArray(val)) return []
  return val
    .map((item): SourceEntry | null => {
      if (typeof item === 'string') return { label: item, url: null, pmid: null }
      if (!item || typeof item !== 'object') return null
      const obj = item as Record<string, unknown>
      const kind = String(obj.kind ?? '').toLowerCase()
      const id = obj.id ? String(obj.id) : ''
      if (kind === 'pmid' && id) {
        return { label: id, url: null, pmid: normalizePmid(id) }
      }
      const url = typeof obj.url === 'string' && isPublicUrl(obj.url) ? obj.url : null
      const label = String(obj.citation ?? obj.title ?? id ?? url ?? '').trim()
      return label ? { label, url, pmid: null } : null
    })
    .filter((x): x is SourceEntry => x !== null)
}

function formatCell(val: unknown): string {
  if (val === null || val === undefined) return '–'
  if (typeof val === 'boolean') return val ? 'Yes' : 'No'
  if (Array.isArray(val)) return val.map(formatCell).join(', ')
  if (typeof val === 'object') return JSON.stringify(val)
  return String(val)
}
</script>

<template>
  <div
    v-if="hasEvidence"
    :id="evidenceRowsId"
    class="mt-3 scroll-mt-24 border-t border-border pt-3"
    data-testid="gda-evidence-panel"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <button
        type="button"
        :aria-expanded="open"
        class="inline-flex cursor-pointer items-center gap-1.5 rounded-sm text-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        @click="open = !open"
      >
        <ChevronDown v-if="open" class="size-4" aria-hidden="true" />
        <ChevronRight v-else class="size-4" aria-hidden="true" />
        <span v-if="totalRows > 0">
          {{ open ? 'Hide' : 'Show' }} {{ totalRows }} scored evidence
          {{ totalRows === 1 ? 'row' : 'rows' }} and curation details
        </span>
        <span v-else>{{ open ? 'Hide' : 'Show' }} full curation details</span>
      </button>
      <a
        v-if="geneCuratorUrl"
        :href="geneCuratorUrl"
        target="_blank"
        rel="noopener noreferrer"
        class="inline-flex items-center gap-1 rounded-sm text-xs text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
      >
        Open in Gene Curator
        <ExternalLink class="size-3" aria-hidden="true" />
        <span class="sr-only">(opens in a new tab)</span>
      </a>
    </div>

    <div v-if="open" class="mt-3 space-y-4">
      <div
        v-if="lumpingSplitting"
        :id="lumpingSplittingId"
        data-testid="gda-lumping-splitting"
        class="scroll-mt-24 space-y-2 rounded-lg border border-border bg-muted/20 p-3 text-xs"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <h5 class="font-semibold text-muted-foreground">
              Lumping &amp; splitting (precuration)
            </h5>
            <Chip
              v-if="lumpingDecisionChip.status === 'warning'"
              kind="status"
              status="warning"
              :label="lumpingDecisionChip.label"
            />
            <Chip v-else kind="neutral" :label="lumpingDecisionChip.label" />
          </div>
          <div class="flex items-center gap-2">
            <a
              v-if="lumpingSplitting.precurationUrl"
              :href="lumpingSplitting.precurationUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-flex items-center gap-1 rounded-sm text-xs text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              Open precuration
              <ExternalLink class="size-3" aria-hidden="true" />
              <span class="sr-only">(opens in a new tab)</span>
            </a>
            <button
              v-if="commentable"
              type="button"
              aria-label="Comment on Lumping & splitting"
              title="Comment on lumping & splitting decision"
              class="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              @click="emit('anchor-comment', 'lumping_splitting')"
            >
              <MessageSquarePlus class="size-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
        <p
          v-if="lumpingSplitting.rationale"
          class="max-w-[75ch] leading-relaxed whitespace-pre-line text-foreground [overflow-wrap:anywhere]"
        >
          {{ lumpingSplitting.rationale }}
        </p>
        <p v-else-if="lumpingSplitting.applicable === false" class="text-muted-foreground">
          Curated as a single gene–disease entity; lumping or splitting was not required in
          precuration.
        </p>
        <div
          v-if="lumpingSplitting.replacedMondoIds.length"
          class="flex flex-wrap items-center gap-1.5"
        >
          <span class="text-muted-foreground">Replaced / merged MONDO terms:</span>
          <OntologyTerm
            v-for="mondoId in lumpingSplitting.replacedMondoIds"
            :id="mondoId"
            :key="mondoId"
          />
        </div>
      </div>

      <div
        v-else-if="commentable"
        :id="lumpingSplittingId"
        data-testid="gda-lumping-splitting-missing"
        class="flex scroll-mt-24 flex-wrap items-center justify-between gap-2 rounded-lg border border-dashed border-border px-3 py-2 text-xs text-muted-foreground"
      >
        <span>
          <strong class="font-medium text-foreground"
            >Lumping &amp; splitting (precuration):</strong
          >
          Not included in this import (re-import from Gene Curator to view inline).
        </span>
        <button
          type="button"
          aria-label="Comment on Lumping & splitting"
          title="Comment on lumping & splitting decision"
          class="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          @click="emit('anchor-comment', 'lumping_splitting')"
        >
          <MessageSquarePlus class="size-3.5" aria-hidden="true" />
        </button>
      </div>

      <div
        v-if="data?.replicated_over_time || data?.meets_very_strong"
        class="flex flex-wrap items-center gap-2"
      >
        <Chip v-if="data?.replicated_over_time" kind="neutral" label="Replicated over time" />
        <Chip v-if="data?.meets_very_strong" kind="neutral" label="Meets very strong criteria" />
      </div>

      <div
        v-if="scoreWarnings.length"
        role="status"
        class="space-y-1 rounded-md border border-warning/30 bg-warning-subtle px-3 py-2 text-xs text-warning"
      >
        <p class="inline-flex items-center gap-1.5 font-medium">
          <TriangleAlert class="size-3.5" aria-hidden="true" />
          Scoring notes
        </p>
        <ul class="list-disc pl-4 text-foreground">
          <li v-for="(w, i) in scoreWarnings" :key="i">{{ w }}</li>
        </ul>
      </div>

      <div v-if="traceRows.length" class="space-y-1.5">
        <div class="flex items-center justify-between gap-2">
          <h5 class="text-xs font-semibold text-muted-foreground">Point breakdown</h5>
          <button
            v-if="commentable"
            type="button"
            aria-label="Comment on Point breakdown"
            title="Comment on this evidence item"
            class="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            @click="emit('anchor-comment', 'score_trace')"
          >
            <MessageSquarePlus class="size-3.5" aria-hidden="true" />
          </button>
        </div>
        <div class="rounded-lg border border-border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead class="text-xs">Section</TableHead>
                <TableHead class="text-xs">Evidence type</TableHead>
                <TableHead class="text-right text-xs">Rows</TableHead>
                <TableHead class="text-right text-xs">Points</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow
                v-for="(tr, idx) in traceRows"
                :key="idx"
                :class="{ 'text-muted-foreground': tr.count === 0 && (tr.points ?? 0) === 0 }"
              >
                <TableCell class="text-xs font-medium">{{ tr.section || '–' }}</TableCell>
                <TableCell class="text-xs">{{ tr.label }}</TableCell>
                <TableCell class="text-right text-xs tabular-nums">{{ tr.count ?? '–' }}</TableCell>
                <TableCell class="text-right text-xs font-medium tabular-nums">
                  <span>{{ tr.points ?? '–' }}</span>
                  <span
                    v-if="tr.rawPoints !== null && tr.points !== null && tr.rawPoints > tr.points"
                    class="ml-1 font-normal text-muted-foreground"
                  >
                    (raw {{ tr.rawPoints }}{{ tr.cap !== null ? `, cap ${tr.cap}` : '' }})
                  </span>
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
        </div>
      </div>

      <div v-for="sec in sections" :key="sec.key" class="space-y-1.5">
        <div class="flex items-center justify-between gap-2">
          <h5 class="text-xs font-semibold text-muted-foreground">
            {{ sec.title }}
            <span class="font-normal tabular-nums">({{ sec.rows.length }})</span>
          </h5>
          <button
            v-if="commentable"
            type="button"
            :aria-label="`Comment on ${sec.title}`"
            title="Comment on this evidence item"
            class="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            @click="emit('anchor-comment', sec.key)"
          >
            <MessageSquarePlus class="size-3.5" aria-hidden="true" />
          </button>
        </div>
        <div class="overflow-x-auto rounded-lg border border-border">
          <!-- Compact 4-column clinical layout for probands (avoids 14-column horizontal overflow) -->
          <Table v-if="isProbandSection(sec)" data-testid="gda-probands-table">
            <TableHeader>
              <TableRow>
                <TableHead class="min-w-[14rem] text-xs">Proband &amp; variant</TableHead>
                <TableHead class="w-24 whitespace-nowrap text-xs">Direction</TableHead>
                <TableHead class="min-w-[15rem] text-xs">Evidence &amp; citation</TableHead>
                <TableHead class="w-16 text-right text-xs tabular-nums">Points</TableHead>
                <TableHead v-if="commentable" class="w-9 text-right text-xs">
                  <span class="sr-only">Comment</span>
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow v-for="(row, rIdx) in visibleRows(sec)" :key="rIdx">
                <TableCell class="align-top text-xs whitespace-normal">
                  <p v-if="row.proband_label" class="font-medium text-foreground">
                    {{ row.proband_label }}
                  </p>
                  <p
                    v-if="row.variant"
                    class="mt-0.5 font-mono text-[11px] leading-snug text-foreground break-words"
                  >
                    {{ row.variant }}
                  </p>
                  <p
                    v-if="probandMetaTags(row).length"
                    class="mt-1 text-[11px] leading-snug text-muted-foreground"
                  >
                    {{ probandMetaTags(row).join(' · ') }}
                  </p>
                </TableCell>
                <TableCell class="align-top text-xs whitespace-nowrap">
                  <Chip
                    v-if="row.direction"
                    kind="status"
                    :status="directionStatus(row.direction)"
                    :label="humanize(String(row.direction))"
                  />
                  <span v-else class="text-muted-foreground">–</span>
                </TableCell>
                <TableCell class="align-top text-xs whitespace-normal">
                  <q
                    v-if="row.evidence_quote"
                    class="block leading-relaxed italic text-muted-foreground"
                  >
                    {{ row.evidence_quote }}
                  </q>
                  <p v-if="row.explanation" class="mt-1 leading-snug text-foreground">
                    {{ row.explanation }}
                  </p>
                  <div v-if="row.pmid" class="mt-1">
                    <OntologyTerm :id="normalizePmid(row.pmid)" source="PubMed" />
                  </div>
                </TableCell>
                <TableCell
                  class="align-top text-right text-xs font-medium tabular-nums whitespace-nowrap"
                >
                  {{ formatCell(row.points ?? row.score) }}
                </TableCell>
                <TableCell v-if="commentable" class="w-9 align-top text-right">
                  <button
                    type="button"
                    :aria-label="`Comment on ${sec.key}[${rIdx}]`"
                    title="Comment on this evidence item"
                    class="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                    @click="emit('anchor-comment', `${sec.key}[${rIdx}]`)"
                  >
                    <MessageSquarePlus class="size-3.5" aria-hidden="true" />
                  </button>
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
          <Table v-else class="min-w-[34rem]">
            <TableHeader>
              <TableRow>
                <TableHead
                  v-for="col in sec.columns"
                  :key="col"
                  :class="[
                    'whitespace-nowrap text-xs',
                    NUMERIC_COLS.has(col) && 'text-right tabular-nums'
                  ]"
                >
                  {{ humanize(col) }}
                </TableHead>
                <TableHead v-if="commentable" class="w-9 text-right text-xs">
                  <span class="sr-only">Comment</span>
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow v-for="(row, rIdx) in visibleRows(sec)" :key="rIdx">
                <TableCell
                  v-for="col in sec.columns"
                  :key="col"
                  :class="[
                    'align-top text-xs',
                    NUMERIC_COLS.has(col)
                      ? 'text-right tabular-nums whitespace-nowrap'
                      : col === 'pmid' || col === 'organism' || col === 'direction'
                        ? 'whitespace-nowrap'
                        : 'whitespace-normal [overflow-wrap:anywhere]'
                  ]"
                >
                  <OntologyTerm
                    v-if="col === 'pmid' && row[col]"
                    :id="normalizePmid(row[col])"
                    source="PubMed"
                  />
                  <Chip
                    v-else-if="col === 'direction' && row[col]"
                    kind="status"
                    :status="directionStatus(row[col])"
                    :label="humanize(String(row[col]))"
                  />
                  <q
                    v-else-if="col === 'evidence_quote' && row[col]"
                    class="italic text-muted-foreground"
                  >
                    {{ row[col] }}
                  </q>
                  <div v-else-if="col === 'sources'" class="flex flex-wrap gap-1.5">
                    <template v-for="(src, sIdx) in parseSources(row[col])" :key="sIdx">
                      <OntologyTerm v-if="src.pmid" :id="src.pmid" source="PubMed" />
                      <a
                        v-else-if="src.url"
                        :href="src.url"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="text-primary underline-offset-4 hover:underline"
                      >
                        {{ src.label }}
                      </a>
                      <span v-else class="text-muted-foreground">{{ src.label }}</span>
                    </template>
                  </div>
                  <span v-else :class="{ 'font-mono': col === 'variant' }">
                    {{ formatCell(row[col]) }}
                  </span>
                </TableCell>
                <TableCell v-if="commentable" class="w-9 align-top text-right">
                  <button
                    type="button"
                    :aria-label="`Comment on ${sec.key}[${rIdx}]`"
                    title="Comment on this evidence item"
                    class="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                    @click="emit('anchor-comment', `${sec.key}[${rIdx}]`)"
                  >
                    <MessageSquarePlus class="size-3.5" aria-hidden="true" />
                  </button>
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
          <div
            v-if="sec.rows.length > DEFAULT_VISIBLE_ROWS + 1"
            class="border-t border-border bg-muted/30 px-3 py-1.5"
          >
            <button
              type="button"
              data-testid="gda-toggle-rows"
              class="inline-flex cursor-pointer items-center gap-1 rounded-sm text-xs font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              @click="toggleSectionRows(sec.key)"
            >
              <template v-if="isSectionExpanded(sec.key)">
                Show fewer (top {{ DEFAULT_VISIBLE_ROWS }} of {{ sec.rows.length }})
              </template>
              <template v-else>
                Show all {{ sec.rows.length }} rows (+{{ sec.rows.length - DEFAULT_VISIBLE_ROWS }}
                more)
              </template>
            </button>
          </div>
        </div>
      </div>

      <dl v-if="notes.length" class="space-y-2 text-xs">
        <div v-for="note in notes" :key="note.label" class="space-y-0.5">
          <dt class="font-medium text-muted-foreground">{{ note.label }}</dt>
          <dd class="max-w-[75ch] leading-relaxed whitespace-pre-line text-foreground">
            {{ note.value }}
          </dd>
        </div>
      </dl>
    </div>
  </div>

  <div
    v-else-if="geneCuratorUrl"
    :id="evidenceRowsId"
    class="mt-3 flex scroll-mt-24 flex-wrap items-center justify-between gap-2 border-t border-border pt-2.5 text-xs text-muted-foreground"
    data-testid="gda-evidence-fallback"
  >
    <span>Detailed evidence rows are available in Gene Curator (re-import to view inline).</span>
    <a
      :href="geneCuratorUrl"
      target="_blank"
      rel="noopener noreferrer"
      class="inline-flex items-center gap-1 rounded-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
    >
      Inspect evidence rows in Gene Curator
      <ExternalLink class="size-3" aria-hidden="true" />
      <span class="sr-only">(opens in a new tab)</span>
    </a>
  </div>
</template>
