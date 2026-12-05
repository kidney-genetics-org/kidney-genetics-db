<script setup lang="ts">
/**
 * Contextual tutorial trigger for the videos whose `pages` match the current route; opens the
 * player in place. Single video renders an "n-min intro" chip; multiple videos group cleanly into
 * a single "Tutorials (n)" dropdown showing each video's title and duration.
 */
import { computed, inject, ref } from 'vue'
import { RouterLink, routeLocationKey } from 'vue-router'
import { ChevronDown, CirclePlay } from 'lucide-vue-next'
import { Chip } from '@/components/shared'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import VideoPlayer from './VideoPlayer.vue'
import { durationMinutes, videoMatchesRoute, type Video } from '@/api/videos'
import { useVideos } from '@/composables/useVideos'

// Optional injection: PageHeader also renders in tests and views mounted without a router
const route = inject(routeLocationKey, null)
const { manifest } = useVideos()

const videos = computed(() => {
  if (!manifest.value || !route) return []
  const pattern = route.matched[route.matched.length - 1]?.path
  return manifest.value.videos.filter(v => videoMatchesRoute(v, route.path, pattern))
})

const open = ref<Video | null>(null)
</script>

<template>
  <div v-if="manifest && videos.length" class="flex shrink-0 items-center gap-2">
    <Chip
      v-if="videos.length === 1 && videos[0]"
      kind="neutral"
      :icon="CirclePlay"
      :label="`${durationMinutes(videos[0].duration)}-min intro`"
      :tooltip="`Watch: ${videos[0].title}`"
      :aria-label="`Watch the ${durationMinutes(videos[0].duration)}-minute intro: ${videos[0].title}`"
      aria-haspopup="dialog"
      class="h-6"
      @click="open = videos[0]"
    />

    <DropdownMenu v-else>
      <DropdownMenuTrigger as-child>
        <button
          type="button"
          data-testid="video-intro-menu"
          class="inline-flex h-6 cursor-pointer items-center gap-1 rounded-md border border-border bg-muted/60 px-2 text-xs font-medium text-foreground transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          <CirclePlay class="size-3.5 text-muted-foreground" aria-hidden="true" />
          <span>Tutorials</span>
          <span class="tabular-nums text-muted-foreground">({{ videos.length }})</span>
          <ChevronDown class="size-3 text-muted-foreground" aria-hidden="true" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" class="w-72">
        <DropdownMenuItem
          v-for="video in videos"
          :key="video.id"
          class="flex items-start justify-between gap-2"
          @click="open = video"
        >
          <span class="flex items-start gap-2">
            <CirclePlay class="mt-0.5 size-3.5 shrink-0 text-primary" aria-hidden="true" />
            <span class="text-xs leading-snug">{{ video.title }}</span>
          </span>
          <span class="shrink-0 text-xs text-muted-foreground tabular-nums">
            {{ durationMinutes(video.duration) }}m
          </span>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>

    <Dialog :open="!!open" @update:open="value => !value && (open = null)">
      <DialogContent v-if="open" class="gap-4 sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>{{ open.title }}</DialogTitle>
          <DialogDescription>{{ open.summary }}</DialogDescription>
        </DialogHeader>
        <VideoPlayer :key="open.id" :manifest="manifest" :video="open" />
        <p class="text-xs text-muted-foreground">
          <RouterLink
            :to="{ path: '/tutorials', hash: `#${open.id}` }"
            class="font-medium text-primary underline-offset-4 hover:underline"
            @click="open = null"
          >
            All tutorials
          </RouterLink>
          <template v-if="manifest.license"> · Licensed {{ manifest.license }}</template>
        </p>
      </DialogContent>
    </Dialog>
  </div>
</template>
