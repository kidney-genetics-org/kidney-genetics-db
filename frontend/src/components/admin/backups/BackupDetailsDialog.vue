<template>
  <Dialog :open="modelValue" @update:open="$emit('update:modelValue', $event)">
    <DialogContent class="max-w-[700px]">
      <DialogHeader>
        <DialogTitle class="flex items-center gap-2"> Backup Details </DialogTitle>
        <DialogDescription> Detailed information about the selected backup. </DialogDescription>
      </DialogHeader>

      <div v-if="backup" class="space-y-3 text-sm">
        <div class="grid grid-cols-[140px_1fr] gap-y-2">
          <span class="font-medium text-muted-foreground">Filename</span>
          <span>{{ backup.filename }}</span>

          <span class="font-medium text-muted-foreground">Status</span>
          <span>
            <StatusBadge :status="backup.status" />
          </span>

          <span class="font-medium text-muted-foreground">File Size</span>
          <span class="tabular-nums">{{ formatSize(backup.file_size_mb) }}</span>

          <span class="font-medium text-muted-foreground">Created</span>
          <span>{{ formatDate(backup.created_at) }}</span>

          <template v-if="backup.completed_at">
            <span class="font-medium text-muted-foreground">Completed</span>
            <span>{{ formatDate(backup.completed_at) }}</span>
          </template>

          <template v-if="backup.duration_seconds">
            <span class="font-medium text-muted-foreground">Duration</span>
            <span>{{ formatDuration(backup.duration_seconds) }}</span>
          </template>

          <span class="font-medium text-muted-foreground">Trigger Source</span>
          <span>
            <Chip kind="neutral" :label="backup.trigger_source" />
          </span>

          <template v-if="backup.description">
            <span class="font-medium text-muted-foreground">Description</span>
            <span>{{ backup.description }}</span>
          </template>

          <template v-if="backup.checksum_sha256">
            <span class="font-medium text-muted-foreground">SHA256 Checksum</span>
            <span class="font-mono text-xs break-all">{{ backup.checksum_sha256 }}</span>
          </template>
        </div>

        <div class="border-t pt-3">
          <div class="grid grid-cols-[140px_1fr] gap-y-2">
            <template v-if="backup.compression_level !== undefined">
              <span class="font-medium text-muted-foreground">Compression Level</span>
              <span>{{ backup.compression_level }}</span>
            </template>

            <span class="font-medium text-muted-foreground">Include Logs</span>
            <span>{{ backup.include_logs ? 'Yes' : 'No' }}</span>

            <span class="font-medium text-muted-foreground">Include Cache</span>
            <span>{{ backup.include_cache ? 'Yes' : 'No' }}</span>
          </div>
        </div>
      </div>

      <div v-else class="py-4 text-center text-sm text-muted-foreground">No backup selected</div>

      <DialogFooter>
        <Button variant="outline" @click="$emit('update:modelValue', false)">Close</Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
</template>

<script setup>
import { useBackupFormatters } from '@/composables/useBackupFormatters'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Chip, StatusBadge } from '@/components/shared'

const { formatSize, formatDate, formatDuration } = useBackupFormatters()

defineProps({
  modelValue: {
    type: Boolean,
    required: true
  },
  backup: {
    type: Object,
    default: null
  }
})

defineEmits(['update:modelValue'])
</script>
