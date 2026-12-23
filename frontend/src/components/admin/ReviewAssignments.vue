<script setup lang="ts">
/**
 * Open review assignments. Genes of someone who can no longer review, and overdue ones, come
 * first: an admin returns such a gene to the pool or gives it to another reviewer.
 */
import { computed, onMounted, ref } from 'vue'
import { toast } from 'vue-sonner'
import {
  listOpenAssignments,
  releaseAssignment,
  type OpenAssignment
} from '@/api/admin/reviewAssignments'
import { getAllUsers } from '@/api/auth'
import { CLINICAL_GROUP_LABELS } from '@/api/reviews'
import { DataState, StatusBadge } from '@/components/shared'
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle
} from '@/components/ui/alert-dialog'
import PendingButton from '@/components/admin/PendingButton.vue'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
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
import type { User } from '@/types/auth'
import { getApiErrorMessage } from '@/utils/apiError'
import { formatDate } from '@/utils/formatDate'

const emit = defineEmits<{ changed: [] }>()

const REVIEWING_ROLES: readonly string[] = ['reviewer', 'curator', 'admin']
const COLLAPSED_ROWS = 10
const DEFAULT_DUE_DAYS = 21

const assignments = ref<OpenAssignment[]>([])
const loading = ref(true)
const error = ref('')
const showAll = ref(false)

const rank = (a: OpenAssignment) => (a.reviewer_eligible ? (a.overdue ? 1 : 2) : 0)
/** The API sorts by due date; the sort is stable */
const sorted = computed(() => [...assignments.value].sort((a, b) => rank(a) - rank(b)))
const stuck = computed(() => assignments.value.filter(a => !a.reviewer_eligible).length)
const overdue = computed(
  () => assignments.value.filter(a => a.reviewer_eligible && a.overdue).length
)
// Never hide a row that needs attention behind "Show all"
const visible = computed(() =>
  showAll.value
    ? sorted.value
    : sorted.value.slice(0, Math.max(COLLAPSED_ROWS, stuck.value + overdue.value))
)

let request = 0
async function load() {
  const current = ++request
  error.value = ''
  try {
    const { data } = await listOpenAssignments()
    if (current === request) assignments.value = data
  } catch (err) {
    if (current === request) error.value = getApiErrorMessage(err)
  } finally {
    if (current === request) loading.value = false
  }
}
onMounted(load)
defineExpose({ load })

// Release dialog
const target = ref<OpenAssignment | null>(null)
const open = ref(false)
/** Id of the reviewer who takes over, or '' for the pool */
const reassignTo = ref<number | ''>('')
const dueDays = ref<number | string>(DEFAULT_DUE_DAYS)
const releasing = ref(false)
const releaseError = ref('')
const users = ref<User[]>([])
const usersError = ref('')

const nameOf = (user: User) => user.full_name || user.username
const candidates = computed(() =>
  users.value
    .filter(
      u => u.is_active && REVIEWING_ROLES.includes(u.role) && u.id !== target.value?.reviewer_id
    )
    .sort((a, b) => nameOf(a).localeCompare(nameOf(b)))
)
const dueDaysValid = computed(() => {
  const days = Number(dueDays.value)
  return Number.isInteger(days) && days >= 1 && days <= 90
})

async function ask(assignment: OpenAssignment) {
  target.value = assignment
  reassignTo.value = ''
  dueDays.value = DEFAULT_DUE_DAYS
  releaseError.value = ''
  usersError.value = ''
  open.value = true
  try {
    users.value = await getAllUsers()
  } catch (err) {
    usersError.value = `Could not load the reviewers: ${getApiErrorMessage(err)}`
  }
}

async function release() {
  const assignment = target.value
  if (!assignment || releasing.value) return
  releasing.value = true
  releaseError.value = ''
  try {
    const { data } = await releaseAssignment(
      assignment.assignment_id,
      reassignTo.value === ''
        ? {}
        : { reassign_to: reassignTo.value, due_days: Number(dueDays.value) }
    )
    toast.success(
      data.new_batch
        ? `${data.gene_symbol} reassigned from ${data.previous_reviewer_name} to ${data.new_batch.reviewer_name}`
        : `${data.gene_symbol} returned to the pool`,
      { duration: 5000 }
    )
    if (target.value === assignment) open.value = false
    emit('changed')
    await load()
  } catch (err) {
    const reason = getApiErrorMessage(err)
    if (open.value && target.value === assignment) releaseError.value = reason
    else {
      toast.error(`Failed to release ${assignment.gene_symbol}: ${reason}`, { duration: Infinity })
    }
    // Somebody else may have closed the assignment meanwhile
    await load()
  } finally {
    releasing.value = false
  }
}
</script>

<template>
  <Card data-testid="open-assignments">
    <CardHeader>
      <CardTitle tag="h2" class="flex flex-wrap items-center gap-2 text-base font-semibold">
        Open assignments
        <StatusBadge v-if="stuck" status="warning" :label="`${stuck} stuck`" />
        <StatusBadge v-if="overdue" status="stale" :label="`${overdue} overdue`" />
      </CardTitle>
      <p v-if="stuck" class="text-sm text-muted-foreground">
        A stuck gene belongs to someone who can no longer review: the account is deactivated or has
        no reviewing role. The gene returns to the pool when the next genes are assigned; you can
        release or reassign it now.
      </p>
    </CardHeader>
    <CardContent class="px-0 pb-0">
      <DataState
        :loading="loading"
        :error="error"
        error-title="Could not load the open assignments"
        :empty="!assignments.length"
        empty-message="No gene is assigned right now."
        class="mx-6 mb-6"
        @retry="load"
      >
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead class="pl-6">Gene</TableHead>
              <TableHead>Reviewer</TableHead>
              <TableHead>Group</TableHead>
              <TableHead class="text-right">Batch</TableHead>
              <TableHead>Due</TableHead>
              <TableHead class="pr-6 text-right"><span class="sr-only">Action</span></TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            <TableRow
              v-for="a in visible"
              :key="a.assignment_id"
              :class="(!a.reviewer_eligible || a.overdue) && 'bg-warning-subtle/50'"
            >
              <TableCell class="pl-6 font-semibold">{{ a.gene_symbol }}</TableCell>
              <TableCell class="whitespace-normal">
                <span class="flex flex-wrap items-center gap-2">
                  {{ a.reviewer_name }}
                  <StatusBadge
                    v-if="!a.reviewer_eligible"
                    status="warning"
                    label="Cannot review"
                    tooltip="The account is deactivated or has no reviewing role"
                  />
                </span>
              </TableCell>
              <TableCell>{{
                CLINICAL_GROUP_LABELS[a.clinical_group] ?? a.clinical_group
              }}</TableCell>
              <TableCell class="text-right tabular-nums">{{ a.batch_number }}</TableCell>
              <TableCell>
                <span class="flex flex-wrap items-center gap-2 tabular-nums">
                  {{ formatDate(a.due_at) }}
                  <StatusBadge v-if="a.overdue" status="stale" label="Overdue" />
                </span>
              </TableCell>
              <TableCell class="pr-6 text-right">
                <Button
                  variant="outline"
                  size="sm"
                  :aria-label="`Release or reassign ${a.gene_symbol}`"
                  @click="ask(a)"
                >
                  Release…
                </Button>
              </TableCell>
            </TableRow>
          </TableBody>
        </Table>
        <div v-if="visible.length < sorted.length" class="border-t px-6 py-3">
          <Button variant="ghost" size="sm" @click="showAll = true">
            Show all {{ sorted.length }}
          </Button>
        </div>
      </DataState>
    </CardContent>

    <AlertDialog v-model:open="open">
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Release {{ target?.gene_symbol }}?</AlertDialogTitle>
          <AlertDialogDescription>
            This takes {{ target?.gene_symbol }} back from {{ target?.reviewer_name }}. Decisions
            already submitted are kept; the undecided records go to the pool or to another reviewer.
          </AlertDialogDescription>
        </AlertDialogHeader>

        <div class="space-y-4">
          <div class="space-y-1.5">
            <Label for="release-to">Next reviewer</Label>
            <select
              id="release-to"
              v-model="reassignTo"
              class="h-9 w-full rounded-md border border-input bg-background px-3 text-sm text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              <option value="">None: return to the pool</option>
              <option v-for="u in candidates" :key="u.id" :value="u.id">
                {{ nameOf(u) }} ({{ u.role }})
              </option>
            </select>
            <p v-if="usersError" role="alert" class="text-xs text-danger">{{ usersError }}</p>
          </div>
          <div v-if="reassignTo !== ''" class="space-y-1.5">
            <Label for="release-due">Days to review (1 to 90)</Label>
            <Input id="release-due" v-model="dueDays" type="number" min="1" max="90" />
          </div>
          <p v-if="releaseError" role="alert" class="text-sm text-danger">{{ releaseError }}</p>
        </div>

        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <PendingButton
            :pending="releasing"
            :disabled="reassignTo !== '' && !dueDaysValid"
            @click="release"
          >
            {{ reassignTo === '' ? 'Return to pool' : 'Reassign' }}
          </PendingButton>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </Card>
</template>
