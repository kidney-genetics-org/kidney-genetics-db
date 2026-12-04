<template>
  <div :class="PAGE_CONTAINER">
    <AdminHeader
      title="Expert review"
      subtitle="Progress per group, open batches and records that need a decision"
    >
      <template #actions>
        <Button variant="outline" size="sm" @click="openInviteDialog">
          <UserPlus class="size-4" aria-hidden="true" />
          Invite reviewer
        </Button>
      </template>
    </AdminHeader>

    <DataState
      :loading="loading"
      :error="error"
      error-title="Could not load expert review overview"
      @retry="load"
    >
      <template v-if="overview">
        <div class="mb-6 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <AdminStatsCard
            title="Associations"
            :value="overview.stats.total_ai_associations"
            :subtitle="`${overview.stats.total_ai_genes} genes, AI-reviewed`"
            :icon="Database"
          />
          <AdminStatsCard
            title="Human-reviewed"
            :value="overview.stats.human_reviewed"
            subtitle="released by an expert"
            :icon="CircleCheck"
          />
          <AdminStatsCard
            title="Under discussion"
            :value="overview.stats.under_discussion"
            subtitle="need a call"
            :icon="MessageSquare"
          />
          <AdminStatsCard
            title="Open batches"
            :value="overview.stats.open_batches"
            :subtitle="`${overview.stats.open_genes} genes assigned`"
            :icon="Layers"
          />
        </div>

        <Card class="mb-6">
          <CardHeader>
            <CardTitle tag="h2" class="flex items-center gap-2 text-base font-semibold">
              <span>Needs attention</span>
              <span
                data-testid="needs-attention-count"
                class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground tabular-nums"
              >
                {{ overview.needs_attention.length }}
              </span>
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p v-if="overview.needs_attention.length === 0" class="text-sm text-muted-foreground">
              No records need attention right now.
            </p>
            <ul v-else class="divide-y divide-border text-sm">
              <li
                v-for="item in overview.needs_attention"
                :key="item.association_id"
                class="flex flex-col gap-2 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-start sm:justify-between"
              >
                <div class="min-w-0 space-y-1">
                  <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <ReviewChip :record="item" />
                    <span class="font-semibold text-foreground">{{ item.gene_symbol }}</span>
                    <span class="text-muted-foreground" aria-hidden="true">·</span>
                    <OntologyTerm :id="item.disease_id" :name="item.disease_name" />
                    <template v-if="item.score !== null && item.score !== undefined">
                      <span class="text-muted-foreground" aria-hidden="true">·</span>
                      <span class="tabular-nums text-muted-foreground">score {{ item.score }}</span>
                    </template>
                    <template v-if="item.reviewer_name">
                      <span class="text-muted-foreground" aria-hidden="true">·</span>
                      <span class="text-muted-foreground"
                        >comment from {{ item.reviewer_name }}</span
                      >
                    </template>
                  </div>
                  <p
                    v-if="item.comment"
                    :title="item.comment"
                    class="max-w-[70ch] truncate text-xs text-muted-foreground"
                  >
                    “{{ item.comment }}”
                  </p>
                </div>
                <div class="flex shrink-0 items-center gap-2">
                  <Button variant="outline" size="sm" as-child>
                    <RouterLink :to="`/curation/associations/${item.gene_symbol}`">
                      Open record
                    </RouterLink>
                  </Button>
                  <a
                    v-if="isPublicUrl(item.external_url)"
                    :href="item.external_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="inline-flex items-center gap-1 rounded-sm px-2 py-1 text-xs font-medium text-primary underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                  >
                    Recurate in Gene Curator
                    <ExternalLink class="size-3" aria-hidden="true" />
                    <span class="sr-only">(opens in a new tab)</span>
                  </a>
                </div>
              </li>
            </ul>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle tag="h2" class="text-base font-semibold">Groups</CardTitle>
          </CardHeader>
          <CardContent class="px-0 pb-0">
            <div
              v-if="assignError"
              role="alert"
              class="mx-6 mb-3 rounded-md border border-danger/30 bg-danger-subtle px-3 py-2 text-sm text-danger"
            >
              {{ assignError }}
            </div>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead class="pl-6">Group</TableHead>
                  <TableHead>Reviewers</TableHead>
                  <TableHead class="text-right">Records</TableHead>
                  <TableHead class="text-right">Genes</TableHead>
                  <TableHead class="text-right">Released</TableHead>
                  <TableHead class="text-right">Open batches</TableHead>
                  <TableHead class="pr-6 text-right">
                    <span class="sr-only">Action</span>
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                <TableRow v-for="row in overview.groups" :key="row.clinical_group">
                  <TableCell class="pl-6 font-semibold">
                    {{ CLINICAL_GROUP_LABELS[row.clinical_group] ?? row.clinical_group }}
                  </TableCell>
                  <TableCell class="whitespace-normal">
                    <span v-if="row.reviewers.length > 0">{{
                      uniqueReviewers(row.reviewers).join(', ')
                    }}</span>
                    <span v-else class="text-muted-foreground">None invited</span>
                  </TableCell>
                  <TableCell class="text-right tabular-nums">{{ row.records }}</TableCell>
                  <TableCell class="text-right tabular-nums">{{ row.genes }}</TableCell>
                  <TableCell class="text-right tabular-nums">{{ row.released }}</TableCell>
                  <TableCell class="text-right tabular-nums">{{ row.open_batches }}</TableCell>
                  <TableCell class="pr-6 text-right">
                    <Button
                      variant="outline"
                      size="sm"
                      :disabled="
                        assigningGroup === row.clinical_group ||
                        row.reviewers.length === 0 ||
                        row.unassigned_genes === 0
                      "
                      @click="assignBatch(row.clinical_group)"
                    >
                      Assign next batch
                    </Button>
                  </TableCell>
                </TableRow>
              </TableBody>
            </Table>
          </CardContent>
        </Card>

        <p class="mt-4 max-w-[80ch] text-sm text-muted-foreground">
          Batches hold 10 genes, highest-scoring first, with all of a gene’s records together.
          “Assign next batch” goes to the reviewer in that group with the fewest open genes;
          reviewers can also pull their own next batch.
        </p>
      </template>
    </DataState>

    <Dialog v-model:open="inviteOpen">
      <DialogContent class="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Invite reviewer</DialogTitle>
          <DialogDescription>
            Creates a reviewer account and emails a 7-day set-password link.
          </DialogDescription>
        </DialogHeader>

        <div v-if="invitedResult" class="space-y-4">
          <div
            role="status"
            data-testid="invite-url-callout"
            class="space-y-3 rounded-lg border border-border bg-muted/40 p-4"
          >
            <p class="text-sm font-medium text-foreground">
              Invitation created for {{ invitedResult.full_name || invitedResult.email }}
            </p>
            <template v-if="invitedResult.invite_url">
              <p class="text-sm text-muted-foreground">
                Email delivery is not enabled in this environment. Copy and share this 7-day
                set-password link directly:
              </p>
              <div class="flex gap-2">
                <Input
                  :model-value="invitedResult.invite_url"
                  readonly
                  aria-label="Invite link"
                  class="font-mono text-xs"
                />
                <Button
                  type="button"
                  variant="outline"
                  class="min-h-11 shrink-0"
                  @click="copyInviteUrl"
                >
                  <Check v-if="copiedInviteUrl" class="size-4" aria-hidden="true" />
                  <Copy v-else class="size-4" aria-hidden="true" />
                  {{ copiedInviteUrl ? 'Copied' : 'Copy' }}
                </Button>
              </div>
            </template>
            <p v-else class="text-sm text-muted-foreground">
              Invitation email sent to {{ invitedResult.email }}.
            </p>
          </div>

          <div
            v-if="invitedResult.gene_curator_status"
            role="status"
            data-testid="gc-provision-status"
            class="space-y-3 rounded-lg border border-border bg-muted/40 p-4"
          >
            <p
              class="text-sm font-medium"
              :class="
                isGeneCuratorIssue(invitedResult.gene_curator_status)
                  ? 'text-danger'
                  : 'text-foreground'
              "
            >
              {{ geneCuratorStatusMessage(invitedResult) }}
            </p>
            <div v-if="invitedResult.gene_curator_setup_url" class="space-y-2">
              <p class="text-sm text-muted-foreground">Gene Curator set-password link:</p>
              <div class="flex gap-2">
                <Input
                  :model-value="invitedResult.gene_curator_setup_url"
                  readonly
                  aria-label="Gene Curator set-password link"
                  class="font-mono text-xs"
                />
                <Button
                  type="button"
                  variant="outline"
                  class="min-h-11 shrink-0"
                  @click="copyGcSetupUrl"
                >
                  <Check v-if="copiedGcSetupUrl" class="size-4" aria-hidden="true" />
                  <Copy v-else class="size-4" aria-hidden="true" />
                  {{ copiedGcSetupUrl ? 'Copied' : 'Copy' }}
                </Button>
              </div>
            </div>
          </div>

          <DialogFooter>
            <Button type="button" class="min-h-11" @click="inviteOpen = false">Done</Button>
          </DialogFooter>
        </div>

        <form v-else class="space-y-4" novalidate @submit.prevent="submitInvite">
          <div class="grid gap-4 sm:grid-cols-2">
            <div class="space-y-1.5">
              <Label for="invite-full-name">Full name</Label>
              <Input
                id="invite-full-name"
                v-model="inviteForm.fullName"
                required
                aria-required="true"
                maxlength="200"
                autocomplete="name"
              />
            </div>
            <div class="space-y-1.5">
              <Label for="invite-email">Email</Label>
              <Input
                id="invite-email"
                v-model="inviteForm.email"
                type="email"
                required
                aria-required="true"
                maxlength="320"
                autocomplete="email"
              />
            </div>
          </div>

          <div class="grid gap-4 sm:grid-cols-2">
            <div class="space-y-1.5">
              <Label for="invite-orcid">ORCID</Label>
              <Input
                id="invite-orcid"
                v-model="inviteForm.orcid"
                placeholder="0000-0002-1825-0097"
                maxlength="19"
                aria-describedby="invite-orcid-help"
              />
              <p id="invite-orcid-help" class="text-xs text-muted-foreground">
                Optional; ISO 7064 checksum validated
              </p>
            </div>
            <div class="space-y-1.5">
              <Label for="invite-affiliation">Affiliation</Label>
              <Input
                id="invite-affiliation"
                v-model="inviteForm.affiliation"
                maxlength="300"
                autocomplete="organization"
              />
            </div>
          </div>

          <fieldset class="space-y-2">
            <legend class="text-sm font-medium leading-none">Clinical group(s)</legend>
            <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label
                v-for="groupKey in CLINICAL_GROUP_KEYS"
                :key="groupKey"
                :for="`invite-group-${groupKey}`"
                class="flex min-h-9 cursor-pointer items-center gap-2 rounded-md border border-border px-2.5 py-1.5 text-sm transition-colors hover:bg-muted/50"
              >
                <input
                  :id="`invite-group-${groupKey}`"
                  type="checkbox"
                  :value="groupKey"
                  :checked="inviteForm.clinicalGroups.includes(groupKey)"
                  class="size-4 shrink-0 rounded border-input accent-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                  @change="toggleGroup(groupKey)"
                />
                <span>{{ CLINICAL_GROUP_LABELS[groupKey] }}</span>
              </label>
            </div>
          </fieldset>

          <div class="space-y-2.5 rounded-md border border-border p-3">
            <label
              for="invite-provision-gc"
              class="flex cursor-pointer items-center gap-2 text-sm font-medium text-foreground"
            >
              <input
                id="invite-provision-gc"
                v-model="inviteForm.provision_gene_curator"
                type="checkbox"
                class="size-4 shrink-0 rounded border-input accent-primary focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              />
              <span>Also create or link Gene Curator account</span>
            </label>
            <div v-if="inviteForm.provision_gene_curator" class="space-y-2 pl-6">
              <div class="flex items-center gap-3">
                <Label for="invite-gc-role" class="shrink-0 text-xs text-muted-foreground">
                  Gene Curator role
                </Label>
                <select
                  id="invite-gc-role"
                  v-model="inviteForm.gene_curator_role"
                  class="h-9 rounded-md border border-input bg-background px-3 text-sm text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                >
                  <option value="reviewer">Reviewer</option>
                  <option value="curator">Curator</option>
                </select>
              </div>
              <p
                v-if="!federationStatus.provisioning_enabled"
                class="text-xs text-muted-foreground"
              >
                Server Gene Curator provisioning env vars are not set yet — invite will still create
                the KGDB account.
              </p>
            </div>
          </div>

          <p v-if="inviteError" role="alert" class="text-sm text-danger">
            {{ inviteError }}
          </p>

          <DialogFooter>
            <Button type="button" variant="outline" class="min-h-11" @click="inviteOpen = false">
              Cancel
            </Button>
            <Button type="submit" class="min-h-11" :disabled="inviting">
              {{ inviting ? 'Sending…' : 'Send invitation' }}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { toast } from 'vue-sonner'
import {
  Check,
  CircleCheck,
  Copy,
  Database,
  ExternalLink,
  Layers,
  MessageSquare,
  UserPlus
} from 'lucide-vue-next'
import { isPublicUrl } from '@/api/curation'
import {
  CLINICAL_GROUP_KEYS,
  CLINICAL_GROUP_LABELS,
  extractReviewApiError,
  reviewsApi,
  type AdminReviewOverview,
  type FederationStatus,
  type GeneCuratorRole,
  type InviteReviewerResponse
} from '@/api/reviews'
import AdminHeader from '@/components/admin/AdminHeader.vue'
import AdminStatsCard from '@/components/admin/AdminStatsCard.vue'
import ReviewChip from '@/components/curation/ReviewChip.vue'
import { DataState, OntologyTerm, PAGE_CONTAINER } from '@/components/shared'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow
} from '@/components/ui/table'

const overview = ref<AdminReviewOverview | null>(null)
const federationStatus = ref<FederationStatus>({
  oauth_enabled: false,
  provisioning_enabled: false,
  comment_sync_enabled: false,
  gene_curator_url: null
})
const loading = ref(true)
const error = ref('')

const assigningGroup = ref<string | null>(null)
const assignError = ref('')

const inviteOpen = ref(false)
const inviting = ref(false)
const inviteError = ref('')
const invitedResult = ref<InviteReviewerResponse | null>(null)
const copiedInviteUrl = ref(false)
const copiedGcSetupUrl = ref(false)

const inviteForm = reactive({
  fullName: '',
  email: '',
  orcid: '',
  affiliation: '',
  clinicalGroups: [] as string[],
  provision_gene_curator: false,
  gene_curator_role: 'reviewer' as GeneCuratorRole
})

async function loadFederationStatus(): Promise<FederationStatus | null> {
  try {
    return (await reviewsApi.getFederationStatus()) ?? null
  } catch {
    return null
  }
}

async function load() {
  loading.value = !overview.value
  error.value = ''
  try {
    const [overviewRes, fedRes] = await Promise.all([
      reviewsApi.getAdminOverview(),
      loadFederationStatus()
    ])
    overview.value = overviewRes
    if (fedRes) {
      federationStatus.value = fedRes
    }
  } catch (err) {
    if (!overview.value) {
      error.value = extractReviewApiError(err, 'Could not load expert review overview.')
    }
  } finally {
    loading.value = false
  }
}

async function assignBatch(clinicalGroup: string) {
  assigningGroup.value = clinicalGroup
  assignError.value = ''
  try {
    const res = await reviewsApi.assignNextBatch(clinicalGroup)
    const unit = res.assigned_count === 1 ? 'gene' : 'genes'
    toast.success(
      `Assigned batch ${res.batch_number} (${res.assigned_count} ${unit}) to ${res.reviewer_name}.`
    )
    await load()
  } catch (err) {
    assignError.value = extractReviewApiError(err, 'Could not assign the next batch.')
  } finally {
    assigningGroup.value = null
  }
}

function uniqueReviewers(reviewers: string[]): string[] {
  return [...new Set(reviewers)]
}

function toggleGroup(groupKey: string) {
  const idx = inviteForm.clinicalGroups.indexOf(groupKey)
  if (idx === -1) {
    inviteForm.clinicalGroups.push(groupKey)
  } else {
    inviteForm.clinicalGroups.splice(idx, 1)
  }
}

function openInviteDialog() {
  inviteForm.fullName = ''
  inviteForm.email = ''
  inviteForm.orcid = ''
  inviteForm.affiliation = ''
  inviteForm.clinicalGroups = []
  inviteForm.provision_gene_curator = false
  inviteForm.gene_curator_role = 'reviewer'
  inviteError.value = ''
  invitedResult.value = null
  copiedInviteUrl.value = false
  copiedGcSetupUrl.value = false
  inviteOpen.value = true
}

function geneCuratorStatusMessage(res: InviteReviewerResponse): string {
  switch (res.gene_curator_status) {
    case 'provisioned':
      return 'Gene Curator account created & linked'
    case 'linked_existing':
      return 'Linked to existing Gene Curator account'
    case 'already_member':
      return 'Already a member in Gene Curator'
    case 'not_configured':
      return (
        res.gene_curator_detail || 'Gene Curator provisioning is not configured on this server.'
      )
    case 'error':
      return res.gene_curator_detail || 'Could not provision Gene Curator account.'
    default:
      return res.gene_curator_detail || res.gene_curator_status || ''
  }
}

function isGeneCuratorIssue(status: string | null | undefined): boolean {
  return status === 'not_configured' || status === 'error'
}

async function submitInvite() {
  inviteError.value = ''
  const fullName = inviteForm.fullName.trim()
  const email = inviteForm.email.trim()
  const orcid = inviteForm.orcid.trim()
  const affiliation = inviteForm.affiliation.trim()

  if (!fullName) {
    inviteError.value = 'Full name is required.'
    return
  }
  if (!email || !email.includes('@')) {
    inviteError.value = 'A valid email address is required.'
    return
  }
  if (inviteForm.clinicalGroups.length === 0) {
    inviteError.value = 'Select at least one clinical group.'
    return
  }

  inviting.value = true
  try {
    const res = await reviewsApi.inviteReviewer({
      full_name: fullName,
      email,
      orcid: orcid || null,
      affiliation: affiliation || null,
      clinical_groups: [...inviteForm.clinicalGroups],
      ...(inviteForm.provision_gene_curator
        ? {
            provision_gene_curator: true,
            gene_curator_role: inviteForm.gene_curator_role
          }
        : {})
    })
    await load()
    if (res.invite_url || res.gene_curator_status || res.gene_curator_setup_url) {
      invitedResult.value = res
      copiedInviteUrl.value = false
      copiedGcSetupUrl.value = false
    } else {
      inviteOpen.value = false
      toast.success(`Invitation sent to ${res.email}.`)
    }
  } catch (err) {
    inviteError.value = extractReviewApiError(err, 'Could not send the invitation.')
  } finally {
    inviting.value = false
  }
}

async function copyInviteUrl() {
  if (!invitedResult.value?.invite_url) return
  await navigator.clipboard?.writeText(invitedResult.value.invite_url)
  copiedInviteUrl.value = true
}

async function copyGcSetupUrl() {
  if (!invitedResult.value?.gene_curator_setup_url) return
  await navigator.clipboard?.writeText(invitedResult.value.gene_curator_setup_url)
  copiedGcSetupUrl.value = true
}

onMounted(load)
</script>
