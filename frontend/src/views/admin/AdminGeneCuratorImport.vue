<script setup lang="ts">
/**
 * Upload of a Gene Curator export (#448): every new curation becomes a KGDB record owned by the
 * gene-curator-import account, a changed one updates its earlier import, and a record that a KGDB
 * curator took over is edited only in KGDB.
 */
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { toast } from 'vue-sonner'
import { AlertTriangle, Loader2, Upload } from 'lucide-vue-next'
import AdminHeader from '@/components/admin/AdminHeader.vue'
import { PAGE_CONTAINER } from '@/components/shared'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import {
  importGeneCuratorExport,
  type ImportReport,
  type ImportRow,
  type SignOffReset
} from '@/api/admin/geneCurator'
import { getAllUsers } from '@/api/auth'
import { getApiErrorMessage } from '@/utils/apiError'
import { formatDate } from '@/utils/formatDate'

const WORKFLOW = '/curation/associations'
/** 422 details: the paths where the upload does not match the pinned export schema */
type SchemaErrors = { errors?: string[] }

const changes = (r: ImportRow) =>
  r.changed_fields?.length
    ? `Changed: ${r.changed_fields.map(f => f.replaceAll('_', ' ')).join(', ')}`
    : ''

type GroupKey = Exclude<keyof ImportReport, 'rows' | 'sign_offs_reset'>
const GROUPS: { key: GroupKey; title: string; detail: (_r: ImportRow) => string }[] = [
  { key: 'created', title: 'Created', detail: () => '' },
  { key: 'already_imported', title: 'Already imported, unchanged (skipped)', detail: () => '' },
  { key: 'replaced', title: 'Replaced an earlier import: review starts over', detail: changes },
  {
    key: 'metadata_updated',
    title: 'Credit or links updated: review kept',
    detail: changes
  },
  {
    key: 'no_association_created',
    title: 'No primary kidney association: recorded',
    detail: () => ''
  },
  {
    key: 'no_association_replaced',
    title: 'No primary kidney association: updated',
    detail: () => ''
  },
  {
    key: 'no_association_archived',
    title: 'No primary kidney association: archived',
    detail: () => ''
  },
  {
    key: 'conflicts',
    title: 'Conflicts (skipped)',
    detail: r => `${r.reason} (${r.existing_source}, ${r.existing_status})`
  },
  { key: 'genes_not_in_kgdb', title: 'Genes not in KGDB', detail: r => r.hgnc_id },
  { key: 'rejected', title: 'Rejected', detail: r => r.reason ?? '' },
  {
    key: 'dropped_fields',
    title: 'Fields not imported',
    detail: r => (r.fields ?? []).join(', ')
  }
]

const file = ref<File | null>(null)
const uploading = ref(false)
const report = ref<ImportReport | null>(null)
const failure = ref<{ title: string; lines: string[] } | null>(null)

// A replaced earlier import is new content too
const imported = computed(() =>
  (['created', 'replaced', 'no_association_created', 'no_association_replaced'] as const).reduce(
    (n, key) => n + (report.value?.[key]?.length ?? 0),
    0
  )
)
const metadataUpdated = computed(() => report.value?.metadata_updated?.length ?? 0)
const signOffsReset = computed(() => report.value?.sign_offs_reset ?? [])
const summary = computed(() => {
  const parts = [`${imported.value} imported`]
  if (metadataUpdated.value) parts.push(`${metadataUpdated.value} updated (credit or links only)`)
  if (signOffsReset.value.length) parts.push(`${signOffsReset.value.length} lost a sign-off`)
  return parts.join(', ')
})

/** The report names a signer by id only */
const userNames = ref<Record<number, string>>({})
async function loadUserNames() {
  try {
    const users = await getAllUsers()
    userNames.value = Object.fromEntries(users.map(u => [u.id, u.full_name || u.username]))
  } catch {
    // The user number still identifies them
  }
}
const signOffText = (r: SignOffReset) => {
  const by =
    r.signed_off_by == null
      ? 'an unknown user'
      : (userNames.value[r.signed_off_by] ?? `user #${r.signed_off_by}`)
  const on = r.signed_off_at ? ` on ${formatDate(r.signed_off_at)}` : ''
  return `${r.sign_off === 'publication' ? 'Published' : 'Reviewed'} by ${by}${on}`
}

const groups = computed(() =>
  GROUPS.map(g => ({ ...g, rows: report.value?.[g.key] ?? [] })).filter(g => g.rows.length)
)
/** The record a row points to: the new draft, the earlier import, or the existing record */
const recordOf = (r: ImportRow) => r.record_id ?? r.existing_record_id

function onFile(event: Event) {
  file.value = (event.target as HTMLInputElement).files?.[0] ?? null
  failure.value = null
}

async function upload() {
  report.value = null
  if (!file.value) {
    failure.value = {
      title: 'Choose a file first',
      lines: ['Select a Gene Curator export (.json).']
    }
    return
  }
  uploading.value = true
  failure.value = null
  try {
    report.value = (await importGeneCuratorExport(file.value)).data
    // Nothing changed (all skipped or rejected) is not a success to celebrate
    const updated = metadataUpdated.value
    const text =
      `Imported ${imported.value} of ${report.value.rows} curations` +
      (updated ? `, updated credit or links of ${updated}` : '')
    if (signOffsReset.value.length) {
      toast.warning(`${text}. ${signOffsReset.value.length} lost a sign-off.`, {
        duration: Infinity
      })
      loadUserNames()
    } else {
      toast[imported.value || updated ? 'success' : 'info'](text)
    }
  } catch (err) {
    const response = (err as { response?: { data?: { error?: { details?: SchemaErrors } } } })
      .response
    const paths = response?.data?.error?.details?.errors
    failure.value = paths?.length
      ? { title: 'Not a Gene Curator export v1', lines: paths }
      : {
          title: 'Import failed',
          lines: [
            response
              ? getApiErrorMessage(err)
              : 'Could not reach the server. Check your connection and try again.'
          ]
        }
    toast.error(failure.value.title)
  } finally {
    uploading.value = false
  }
}
</script>

<template>
  <div :class="PAGE_CONTAINER">
    <AdminHeader title="Gene Curator Import" subtitle="Import finished Gene Curator curations" />

    <Card class="py-0">
      <CardContent class="space-y-4 p-6">
        <p class="text-sm text-muted-foreground">
          Upload the JSON from Gene Curator's export (one page or a list of pages, up to 20 MB).
          Each new curation becomes a record owned by the
          <code class="text-foreground">gene-curator-import</code> account: a draft, or published
          pending a human review if an AI approved it. Review it under
          <RouterLink :to="WORKFLOW" class="underline">Curated associations</RouterLink>.
        </p>
        <p class="text-sm text-muted-foreground" data-testid="gc-reupload">
          <strong class="font-medium text-foreground">Uploading again changes records:</strong>
          unchanged curations are skipped, but one that changed in Gene Curator replaces its earlier
          import. If the reviewed content changed, its review starts over and
          <strong class="font-medium text-foreground">a human sign-off is lost</strong>. Records
          that a KGDB curator has edited are left alone.
        </p>
        <p class="text-sm text-muted-foreground">
          To make the file, call
          <code class="break-all text-foreground"
            >GET &lt;Gene Curator&gt;/api/v1/export/curations?scope_name=kidney-genetics</code
          >
          with the token of a kidney-genetics scope member (without it the evidence block is empty,
          so no summary or diagnostics are imported). Follow <code>next_cursor</code> through every
          page and upload the pages as one JSON list, e.g. <code>jq -s . page*.json</code>.
        </p>
        <form class="flex flex-col gap-3 sm:flex-row sm:items-end" @submit.prevent="upload">
          <div class="min-w-0 flex-1 space-y-1">
            <Label for="gc-export-file">Export file (.json)</Label>
            <input
              id="gc-export-file"
              type="file"
              accept=".json,application/json"
              :disabled="uploading"
              class="block w-full min-w-0 rounded-md border border-input bg-transparent px-3 py-1.5 text-sm file:mr-3 file:border-0 file:bg-transparent file:text-sm file:font-medium focus-visible:ring-[3px] focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-50"
              @change="onFile"
            />
          </div>
          <Button type="submit" :disabled="uploading">
            <Loader2 v-if="uploading" class="size-4 motion-safe:animate-spin" aria-hidden="true" />
            <Upload v-else class="size-4" aria-hidden="true" />
            {{ uploading ? 'Importing…' : 'Import' }}
          </Button>
        </form>
      </CardContent>
    </Card>

    <section class="mt-6 space-y-4">
      <!-- Announce the outcome only, not every report row -->
      <div aria-live="polite" class="space-y-4">
        <Alert v-if="failure" variant="destructive" data-testid="gc-failure">
          <AlertTriangle class="size-4" aria-hidden="true" />
          <AlertTitle>{{ failure.title }}</AlertTitle>
          <AlertDescription>
            <ul class="list-disc space-y-0.5 pl-4 break-words">
              <li v-for="line in failure.lines" :key="line">
                <code>{{ line }}</code>
              </li>
            </ul>
          </AlertDescription>
        </Alert>
        <h2 v-if="report" class="text-lg font-semibold">
          {{ report.rows }} curations in the file, {{ summary }}
        </h2>
      </div>

      <template v-if="report">
        <Alert
          v-if="signOffsReset.length"
          class="border-warning/30 bg-warning-subtle"
          data-testid="gc-sign_offs_reset"
        >
          <AlertTriangle class="size-4 text-warning" aria-hidden="true" />
          <AlertTitle class="text-warning">
            {{ signOffsReset.length }}
            {{ signOffsReset.length === 1 ? 'record needs' : 'records need' }} a new review
          </AlertTitle>
          <AlertDescription class="text-foreground">
            <p>
              Their reviewed content changed in Gene Curator, so this import removed a sign-off:
            </p>
            <ul class="mt-1 divide-y divide-warning/30">
              <li
                v-for="r in signOffsReset"
                :key="r.curation_id"
                class="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 py-1.5"
              >
                <RouterLink
                  :to="`${WORKFLOW}/${r.gene_symbol}`"
                  class="font-medium underline underline-offset-4"
                  >{{ r.gene_symbol }}</RouterLink
                >
                <span class="text-xs break-all">{{ r.entity_key }}</span>
                <span class="text-xs tabular-nums">Record #{{ r.record_id }}</span>
                <span class="w-full">{{ signOffText(r) }}</span>
                <span v-if="changes(r)" class="w-full text-xs text-muted-foreground">{{
                  changes(r)
                }}</span>
              </li>
            </ul>
          </AlertDescription>
        </Alert>
        <p v-if="!groups.length" class="text-sm text-muted-foreground">The file had no rows.</p>
        <Card v-for="g in groups" :key="g.key" class="py-0" :data-testid="`gc-${g.key}`">
          <CardContent class="p-4">
            <h3 class="mb-2 font-medium">
              {{ g.title }}
              <span class="tabular-nums text-muted-foreground">{{ g.rows.length }}</span>
            </h3>
            <ul class="divide-y text-sm">
              <li
                v-for="r in g.rows"
                :key="r.curation_id"
                class="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 py-1.5"
              >
                <span class="font-medium">{{ r.gene_symbol }}</span>
                <span class="text-xs text-muted-foreground break-all">{{ r.entity_key }}</span>
                <span v-if="recordOf(r)" class="text-xs tabular-nums"
                  >Record #{{ recordOf(r) }}</span
                >
                <span v-if="g.detail(r)" class="w-full text-muted-foreground break-words">{{
                  g.detail(r)
                }}</span>
              </li>
            </ul>
          </CardContent>
        </Card>
      </template>
    </section>
  </div>
</template>
