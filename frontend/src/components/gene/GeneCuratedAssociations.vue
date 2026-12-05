<template>
  <Card v-if="records.length || noAssociation" class="gap-4">
    <CardHeader v-if="!standalone" class="pb-2">
      <CardTitle tag="h2" class="text-base">
        Expert-reviewed associations
        <span
          v-if="records.length > 1"
          data-testid="gda-count"
          class="ml-1 font-normal text-muted-foreground tabular-nums"
          >· {{ records.length }}</span
        >
      </CardTitle>
    </CardHeader>
    <!-- The page header names the gene; this keeps the outline h1 > h2 > h3 -->
    <h2 v-else class="sr-only">Curated associations</h2>
    <CardContent class="space-y-4 text-sm">
      <!-- Several entities: one line each, so the count and what separates them read first (#539) -->
      <!-- Below sm the rows stack (disease, then MOI and class) so no column scrolls out of view -->
      <Table v-if="records.length > 1" data-testid="gda-overview" class="max-sm:block">
        <TableCaption class="mt-0 mb-2 caption-top text-left text-xs max-sm:block">
          {{ records.length }} associations, each a separate gene–disease entity with its own
          classification: different classes are not a conflict.
        </TableCaption>
        <TableHeader class="max-sm:sr-only">
          <TableRow>
            <TableHead>Disease</TableHead>
            <TableHead class="w-14">MOI</TableHead>
            <TableHead>Classification</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody class="max-sm:block">
          <TableRow
            v-for="r in sorted"
            :key="r.id"
            data-testid="gda-overview-row"
            class="max-sm:block max-sm:py-2"
          >
            <TableCell class="align-top whitespace-normal max-sm:block max-sm:px-0 max-sm:py-0.5">
              <a
                :href="`#gda-${r.id}`"
                class="rounded-sm underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                @click="emit('select-association', r.id)"
                >{{ r.disease_name }}</a
              >
              <span class="ml-1 font-mono text-xs whitespace-nowrap text-muted-foreground">{{
                r.disease_id
              }}</span>
            </TableCell>
            <TableCell class="align-top max-sm:inline-block max-sm:px-0 max-sm:pr-2"
              ><MoiChip :moi="r.moi"
            /></TableCell>
            <TableCell class="align-top whitespace-normal max-sm:inline-block max-sm:px-0">
              <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                <SusceptibilityChip
                  v-if="isRisk(r)"
                  :strength="r.evidence_strength"
                  :odds-ratio="r.odds_ratio"
                />
                <Chip v-else :classification="r.evidence_strength" />
                <span class="text-xs text-muted-foreground">
                  {{ isRisk(r) ? 'Susceptibility' : 'Mendelian' }}
                  <template v-if="r.shared_risk_allele_genes?.length">
                    · allele shared with {{ r.shared_risk_allele_genes.join(', ') }}
                  </template>
                </span>
              </div>
            </TableCell>
          </TableRow>
        </TableBody>
      </Table>

      <!-- Gene Curator found no primary kidney association (#535); a real association wins -->
      <section
        v-if="!records.length && noAssociation"
        data-testid="gda-no-association"
        class="@container space-y-3"
      >
        <h3 class="font-semibold">No primary kidney gene–disease association (curated)</h3>
        <ReviewChip :record="noAssociation" />
        <div
          :class="[
            'grid gap-4',
            noAssociation.non_kidney_entities.length || noAssociation.sources_checked.length
              ? '@[48rem]:grid-cols-2'
              : ''
          ]"
        >
          <div class="space-y-2.5">
            <p class="max-w-[75ch] leading-relaxed whitespace-pre-line [overflow-wrap:anywhere]">
              {{ noAssociation.rationale }}
            </p>
            <p
              v-if="noAssociation.evidence_summary"
              class="max-w-[75ch] leading-relaxed whitespace-pre-line text-muted-foreground [overflow-wrap:anywhere]"
            >
              {{ noAssociation.evidence_summary }}
            </p>
            <!-- Provenance fields share Association's names; the fields it lacks render nothing -->
            <AssociationProvenance :record="noAssociation as unknown as Association">
              <template v-if="noAssociation.approved_at">
                <dt class="text-muted-foreground">Approved</dt>
                <dd class="tabular-nums">{{ noAssociation.approved_at.slice(0, 10) }}</dd>
              </template>
            </AssociationProvenance>
          </div>
          <div class="space-y-3 text-xs">
            <div v-if="noAssociation.non_kidney_entities.length" class="space-y-1">
              <h4 class="font-medium text-muted-foreground">Diseases outside the kidney</h4>
              <ul class="space-y-1.5">
                <li
                  v-for="(e, i) in noAssociation.non_kidney_entities"
                  :key="i"
                  class="[overflow-wrap:anywhere]"
                >
                  <OntologyTerm v-if="e.mondo_id" :id="e.mondo_id" :name="e.disease_name" />
                  <span v-else>{{ e.disease_name }}</span>
                  <span v-if="e.mode_of_inheritance" class="text-muted-foreground">
                    · {{ e.mode_of_inheritance }}</span
                  >
                  <span v-if="e.note" class="block text-muted-foreground">{{ e.note }}</span>
                  <span v-if="e.kidney_phenotype_via" class="block"
                    >Kidney phenotype via {{ e.kidney_phenotype_via }}</span
                  >
                </li>
              </ul>
            </div>
            <div v-if="noAssociation.sources_checked.length" class="space-y-1">
              <h4 class="font-medium text-muted-foreground">Sources checked</h4>
              <ul class="space-y-1.5">
                <li
                  v-for="(s, i) in noAssociation.sources_checked"
                  :key="i"
                  class="[overflow-wrap:anywhere]"
                >
                  <span class="font-medium">{{ SOURCE_LABELS[s.source] ?? s.source }}</span>
                  <template v-if="s.finding"> · {{ s.finding }}</template>
                  <span v-if="s.record_ids?.length" class="ml-1 font-mono text-muted-foreground">{{
                    s.record_ids.join(', ')
                  }}</span>
                  <template v-if="s.pmid">
                    · <OntologyTerm :id="s.pmid" source="PubMed" />
                  </template>
                  <q v-if="s.evidence_quote" class="block text-muted-foreground italic">{{
                    s.evidence_quote
                  }}</q>
                </li>
              </ul>
            </div>
          </div>
        </div>
      </section>

      <!-- Susceptibility is listed apart and never with Mendelian strength colours (#437) -->
      <section
        v-for="group in groups"
        :key="group.type"
        :data-testid="`gda-${group.type}`"
        class="space-y-2"
      >
        <h3 class="text-xs font-medium text-muted-foreground">
          {{ RELATIONSHIP_LABELS[group.type] }}
        </h3>
        <ul class="divide-y divide-border">
          <li
            v-for="r in group.records"
            :id="`gda-${r.id}`"
            :key="r.id"
            :class="[
              '@container scroll-mt-24 space-y-3 py-4',
              activeAssociationId != null && r.id === activeAssociationId
                ? 'rounded-lg bg-muted/25 px-3 ring-1 ring-primary/35'
                : 'first:pt-0 last:pb-0'
            ]"
          >
            <!-- The disease names the entity; its class and inheritance follow -->
            <h4 class="font-semibold [overflow-wrap:anywhere]">
              <OntologyTerm
                :id="r.disease_id"
                :name="r.disease_name"
                :href="diseaseUrl(r.disease_id)"
              />
            </h4>
            <div class="flex flex-wrap items-center gap-2">
              <Chip
                v-if="activeAssociationId != null && r.id === activeAssociationId"
                kind="neutral"
                label="Reviewing now"
              />
              <MoiChip :moi="r.moi" />
              <SusceptibilityChip
                v-if="isRisk(r)"
                :strength="r.evidence_strength"
                :odds-ratio="r.odds_ratio"
              />
              <Chip v-else :classification="r.evidence_strength" />
              <ReviewChip :record="r" />
              <Chip
                v-if="r.clinical_group"
                kind="neutral"
                :label="clinicalGroupLabel(r.clinical_group.primary)"
                :tooltip="`Curated clinical group: ${clinicalGroupText(r.clinical_group)}`"
              />
              <Chip
                v-if="lumpingChip(r)"
                kind="neutral"
                :label="lumpingChip(r)!.label"
                :tooltip="lumpingChip(r)!.tooltip"
              />
              <Chip
                v-if="hasShortReadLimit(r.diagnostics)"
                status="warning"
                label="Short-read limit"
                :tooltip="SHORT_READ_NOTE"
              />
            </div>
            <p v-if="r.risk_allele" class="text-muted-foreground [overflow-wrap:anywhere]">
              Risk allele <span class="font-mono text-xs text-foreground">{{ r.risk_allele }}</span>
              <template v-if="r.shared_risk_allele_genes?.length">
                · also curated for
                <template v-for="(g, i) in r.shared_risk_allele_genes" :key="g"
                  >{{ i ? ', ' : ''
                  }}<RouterLink :to="`/curation/associations/${g}`" :class="LINK">{{
                    g
                  }}</RouterLink></template
                >: shared evidence, count it once
              </template>
            </p>
            <!-- Synopsis spans full readable width (65-75ch); provenance sits beside diagnostics only when diagnostics exist -->
            <div v-if="r.evidence_summary" class="space-y-1.5">
              <p class="text-xs font-medium text-muted-foreground">Synopsis</p>
              <p
                class="w-full max-w-[75ch] leading-relaxed whitespace-pre-line text-foreground [overflow-wrap:anywhere]"
              >
                {{ r.evidence_summary }}
              </p>
            </div>
            <div
              :class="['grid gap-4', hasDiagnostics(r.diagnostics) ? '@[48rem]:grid-cols-2' : '']"
            >
              <AssociationProvenance :record="r" :show-moi="false">
                <template v-if="r.citations.length">
                  <dt class="text-muted-foreground">Citations</dt>
                  <dd>
                    <OntologyTermList
                      :terms="r.citations.map(id => ({ id }))"
                      source="PubMed"
                      :max="6"
                    />
                  </dd>
                </template>
                <template v-if="r.published_at">
                  <dt class="text-muted-foreground">Published</dt>
                  <dd class="tabular-nums">{{ r.published_at.slice(0, 10) }}</dd>
                </template>
              </AssociationProvenance>
              <AssociationDiagnostics
                v-if="hasDiagnostics(r.diagnostics)"
                :diagnostics="r.diagnostics"
                heading="h5"
              />
            </div>
            <AssociationEvidence
              :record="r"
              :default-open="expandEvidence"
              :commentable="commentable"
              @anchor-comment="path => emit('anchor-comment', r.id, path)"
            />
          </li>
        </ul>
      </section>
      <RouterLink v-if="!standalone" to="/curation/associations" :class="['text-xs', LINK]">
        All expert-reviewed associations
      </RouterLink>
    </CardContent>
  </Card>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { RouterLink } from 'vue-router'
import {
  diseaseUrl,
  clinicalGroupLabel,
  clinicalGroupText,
  hasShortReadLimit,
  SHORT_READ_NOTE,
  RELATIONSHIP_LABELS,
  RELATIONSHIP_TYPES,
  strengthsFor,
  type Association,
  type NoAssociationAssessment
} from '@/api/curation'
import AssociationDiagnostics from '@/components/curation/AssociationDiagnostics.vue'
import AssociationEvidence from '@/components/curation/AssociationEvidence.vue'
import AssociationProvenance from '@/components/curation/AssociationProvenance.vue'
import MoiChip from '@/components/curation/MoiChip.vue'
import ReviewChip from '@/components/curation/ReviewChip.vue'
import SusceptibilityChip from '@/components/curation/SusceptibilityChip.vue'
import { Chip, OntologyTerm, OntologyTermList } from '@/components/shared'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRow
} from '@/components/ui/table'

// The gene's published records; GeneDetail fetches them before first paint so the card never pops in
// standalone: the page header and breadcrumb already name the list and link back
// noAssociation: Gene Curator's "no primary kidney association" assessment, shown without records
const props = withDefaults(
  defineProps<{
    records: Association[]
    standalone?: boolean
    expandEvidence?: boolean
    commentable?: boolean
    activeAssociationId?: number | null
    noAssociation?: NoAssociationAssessment | null
  }>(),
  { commentable: false, activeAssociationId: null }
)

const emit = defineEmits<{
  'anchor-comment': [associationId: number, anchorPath: string]
  'select-association': [associationId: number]
}>()

const SOURCE_LABELS: Record<string, string> = {
  clingen: 'ClinGen',
  gencc: 'GenCC',
  omim: 'OMIM',
  hpo: 'HPO',
  genereviews: 'GeneReviews',
  literature: 'Literature',
  other: 'Other'
}

const LINK =
  'rounded-sm text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none'
const typeOf = (r: Association) => r.relationship_type ?? 'mendelian'
const isRisk = (r: Association) => typeOf(r) === 'susceptibility'

function hasDiagnostics(d: Association['diagnostics']): boolean {
  if (!d) return false
  return Boolean(
    d.recommended_transcript ||
    d.detectability?.length ||
    d.detectability_note ||
    d.resources?.length
  )
}

function lumpingChip(r: Association): { label: string; tooltip: string } | null {
  const raw = r.evidence_data?.lumping_splitting
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const ls = raw as Record<string, unknown>
  const decision = typeof ls.decision === 'string' ? ls.decision.trim().toLowerCase() : ''
  if (decision !== 'lump' && decision !== 'split') return null
  const label = decision === 'lump' ? 'Lumped' : 'Split'
  const rationale =
    typeof ls.rationale === 'string' && ls.rationale.trim() ? ls.rationale.trim() : null
  return {
    label,
    tooltip: rationale
      ? `Precuration ${decision} decision: ${rationale}`
      : `Precuration ${decision} decision`
  }
}

// Mendelian first, then strongest class, then disease name: never the order of MONDO IDs
const sorted = computed(() =>
  [...props.records].sort(
    (a, b) =>
      RELATIONSHIP_TYPES.indexOf(typeOf(a)) - RELATIONSHIP_TYPES.indexOf(typeOf(b)) ||
      strengthsFor(typeOf(a)).indexOf(a.evidence_strength) -
        strengthsFor(typeOf(b)).indexOf(b.evidence_strength) ||
      a.disease_name.localeCompare(b.disease_name)
  )
)

const groups = computed(() =>
  RELATIONSHIP_TYPES.map(type => ({
    type,
    records: sorted.value.filter(r => typeOf(r) === type)
  })).filter(g => g.records.length)
)
</script>
