/**
 * Lightweight store for the reviewer's open assignment count shown in AppHeader.
 */

import { defineStore } from 'pinia'
import { ref } from 'vue'
import { reviewsApi } from '@/api/reviews'
import { useAuthStore } from './auth'

export const useReviewsStore = defineStore('reviews', () => {
  const openCount = ref<number>(0)
  const loaded = ref<boolean>(false)

  async function refreshOpenCount(): Promise<void> {
    const auth = useAuthStore()
    if (!auth.isReviewer) {
      openCount.value = 0
      loaded.value = false
      return
    }
    try {
      openCount.value = await reviewsApi.getOpenCount()
      loaded.value = true
    } catch {
      // Non-blocking header indicator; keep last known count without toasting
    }
  }

  function reset(): void {
    openCount.value = 0
    loaded.value = false
  }

  return { openCount, loaded, refreshOpenCount, reset }
})
