<script setup lang="ts">
/** Flags renal-neoplasia (tumour-predisposition) genes; the backend decides which (#447). */
import { Ribbon } from 'lucide-vue-next'
import Chip from './Chip.vue'
import { STATUS_TONE_CLASSES } from '@/utils/status'
</script>

<template>
  <Chip
    kind="neutral"
    :icon="Ribbon"
    label="Renal neoplasia"
    :class="STATUS_TONE_CLASSES.warning"
    tooltip="Assigned strictly from HPO Renal neoplasm (HP:0009726) annotations; genes without renal-neoplasm HPO terms are not flagged. ClinGen/GenCC assertions still count toward the score."
  />
</template>
