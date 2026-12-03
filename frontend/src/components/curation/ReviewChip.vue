<script setup lang="ts">
/** A Gene Curator import only an AI approved: pending, then done, KGDB human review (#639) */
import { computed } from 'vue'
import type { Association } from '@/api/curation'
import { Chip } from '@/components/shared'

const props = defineProps<{
  record: Pick<
    Association,
    | 'approval_kind'
    | 'approval_model'
    | 'human_reviewed_at'
    | 'human_reviewer_name'
    | 'review_state'
  >
}>()

const chip = computed(() => {
  const r = props.record
  if (r.approval_kind !== 'ai') return null
  const model = r.approval_model ? ` (${r.approval_model})` : ''
  if (r.human_reviewed_at) {
    const by = r.human_reviewer_name ? ` by ${r.human_reviewer_name}` : ''
    return {
      status: 'approved',
      label: 'Human-reviewed',
      tooltip: `First approved by an AI reviewer${model}; reviewed${by} in KGDB on ${r.human_reviewed_at.slice(0, 10)}.`
    }
  }
  if (r.review_state === 'in_review') {
    return {
      status: 'in_expert_review',
      tooltip: 'Assigned to a domain expert for review in KGDB.'
    }
  }
  if (r.review_state === 'changes_requested') {
    return {
      status: 'changes_requested',
      tooltip: 'A domain expert requested minor edits in Gene Curator before release.'
    }
  }
  if (r.review_state === 'under_discussion') {
    return {
      status: 'under_expert_discussion',
      tooltip: 'Under expert discussion; record remains visible until a new version is released.'
    }
  }
  return {
    status: 'warning',
    label: 'AI-reviewed · pending human review',
    tooltip: `Approved in Gene Curator by an AI reviewer${model}; a KGDB curator has not reviewed it yet.`
  }
})
</script>

<template>
  <Chip v-if="chip" v-bind="chip" />
</template>
