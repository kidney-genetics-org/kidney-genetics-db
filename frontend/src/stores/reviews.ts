/**
 * Lightweight store for the reviewer's open assignments shown in AppHeader,
 * UserMenu, and the Curated Associations task strip.
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { reviewsApi } from '@/api/reviews'
import { useAuthStore } from './auth'

export const useReviewsStore = defineStore('reviews', () => {
  const openCount = ref<number>(0)
  const openSymbols = ref<string[]>([])
  const batchNumber = ref<number | null>(null)
  const loaded = ref<boolean>(false)
  const queueLoaded = ref<boolean>(false)

  const openSymbolSet = computed(() => new Set(openSymbols.value))

  async function refreshOpenCount(): Promise<void> {
    const auth = useAuthStore()
    if (!auth.canReview) {
      reset()
      return
    }
    try {
      const count = await reviewsApi.getOpenCount()
      openCount.value = count
      loaded.value = true
      if (count === 0) {
        openSymbols.value = []
        queueLoaded.value = true
      } else if (queueLoaded.value) {
        // Keep cached open gene chips in sync after a review is submitted
        await refreshOpenQueue()
      }
    } catch {
      // Non-blocking header indicator; keep last known count without toasting
    }
  }

  async function refreshOpenQueue(): Promise<void> {
    const auth = useAuthStore()
    if (!auth.canReview) {
      reset()
      return
    }
    try {
      const queue = await reviewsApi.getMyQueue()
      batchNumber.value = queue.batch_number
      openSymbols.value = queue.rows.filter(r => r.state === 'assigned').map(r => r.gene_symbol)
      openCount.value = queue.open_genes
      loaded.value = true
      queueLoaded.value = true
    } catch {
      // Non-blocking; leave previous chips intact
    }
  }

  function reset(): void {
    openCount.value = 0
    openSymbols.value = []
    batchNumber.value = null
    loaded.value = false
    queueLoaded.value = false
  }

  return {
    openCount,
    openSymbols,
    openSymbolSet,
    batchNumber,
    loaded,
    queueLoaded,
    refreshOpenCount,
    refreshOpenQueue,
    reset
  }
})
