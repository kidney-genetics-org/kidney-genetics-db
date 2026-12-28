<script setup lang="ts">
/**
 * The one admin confirmation for destructive or heavy actions (AlertDialog). The description
 * names the scope and what cannot be undone; `danger` styles the confirm button with the
 * danger token. Escape and Cancel close without emitting `confirm`.
 *
 * Confirming closes the dialog, unless `pending` is given: then it stays open to show the
 * progress, and the parent closes it once the action has succeeded.
 */
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle
} from '@/components/ui/alert-dialog'
import { buttonVariants } from '@/components/ui/button'
import PendingButton from './PendingButton.vue'

const open = defineModel<boolean>('open', { default: false })

withDefaults(
  defineProps<{
    title: string
    description?: string
    confirmLabel: string
    danger?: boolean
    disabled?: boolean
    pending?: boolean
  }>(),
  { description: '', danger: false, disabled: false, pending: undefined }
)

defineEmits<{ confirm: [] }>()
</script>

<template>
  <AlertDialog v-model:open="open">
    <AlertDialogContent>
      <AlertDialogHeader>
        <AlertDialogTitle>{{ title }}</AlertDialogTitle>
        <AlertDialogDescription as-child>
          <div class="space-y-2 text-sm text-muted-foreground">
            <slot>
              <p>{{ description }}</p>
            </slot>
          </div>
        </AlertDialogDescription>
      </AlertDialogHeader>
      <AlertDialogFooter>
        <AlertDialogCancel>Cancel</AlertDialogCancel>
        <PendingButton
          v-if="pending !== undefined"
          :variant="danger ? 'destructive' : 'default'"
          :disabled="disabled"
          :pending="pending"
          @click="$emit('confirm')"
        >
          {{ confirmLabel }}
        </PendingButton>
        <AlertDialogAction
          v-else
          :class="danger ? buttonVariants({ variant: 'destructive' }) : undefined"
          :disabled="disabled"
          @click="$emit('confirm')"
        >
          {{ confirmLabel }}
        </AlertDialogAction>
      </AlertDialogFooter>
    </AlertDialogContent>
  </AlertDialog>
</template>
