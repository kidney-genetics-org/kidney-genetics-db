<script setup lang="ts">
/**
 * The confirm button of a dialog that stays open until the server has answered (an
 * AlertDialogAction would close it at once). While `pending` it ignores clicks but stays
 * focusable: disabling the focused button would drop the keyboard focus behind the dialog.
 */
import { Button, type ButtonVariants } from '@/components/ui/button'

defineProps<{ pending: boolean; disabled?: boolean; variant?: ButtonVariants['variant'] }>()
const emit = defineEmits<{ click: [] }>()
</script>

<template>
  <Button
    :variant="variant"
    :disabled="disabled"
    :aria-disabled="pending || undefined"
    class="aria-disabled:cursor-default aria-disabled:opacity-50"
    @click="pending || emit('click')"
  >
    <slot />
  </Button>
</template>
