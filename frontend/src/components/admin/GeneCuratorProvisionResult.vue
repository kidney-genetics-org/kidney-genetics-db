<script setup lang="ts">
/** Outcome of creating or linking a Gene Curator account, with its set-password link. */
import { computed, ref } from 'vue'
import { Check, Copy, TriangleAlert } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { provisionOutcome } from './geneCuratorStatus'

const props = defineProps<{
  status: string
  detail?: string | null
  setupUrl?: string | null
}>()

const outcome = computed(() => provisionOutcome(props.status, props.detail))
const copied = ref(false)

async function copySetupUrl() {
  if (!props.setupUrl) return
  await navigator.clipboard?.writeText(props.setupUrl)
  copied.value = true
}
</script>

<template>
  <div
    :role="outcome.kind === 'action' ? 'alert' : 'status'"
    class="space-y-3 rounded-lg border p-4"
    :class="
      outcome.kind === 'action'
        ? 'border-warning/30 bg-warning-subtle'
        : 'border-border bg-muted/40'
    "
  >
    <div v-if="outcome.kind === 'action'" class="space-y-1 text-sm">
      <p class="flex items-center gap-2 font-medium text-warning">
        <TriangleAlert class="size-4 shrink-0" aria-hidden="true" />
        Action needed: the account is not linked yet
      </p>
      <p class="text-foreground">{{ outcome.message }}</p>
    </div>
    <p
      v-else
      class="text-sm font-medium"
      :class="outcome.kind === 'failed' ? 'text-danger' : 'text-foreground'"
    >
      {{ outcome.message }}
    </p>
    <div v-if="setupUrl" class="space-y-2">
      <p class="text-sm text-muted-foreground">Gene Curator set-password link:</p>
      <div class="flex gap-2">
        <Input
          :model-value="setupUrl"
          readonly
          aria-label="Gene Curator set-password link"
          class="font-mono text-xs"
        />
        <Button type="button" variant="outline" class="min-h-11 shrink-0" @click="copySetupUrl">
          <Check v-if="copied" class="size-4" aria-hidden="true" />
          <Copy v-else class="size-4" aria-hidden="true" />
          {{ copied ? 'Copied' : 'Copy' }}
        </Button>
      </div>
    </div>
  </div>
</template>
