/**
 * Lightweight store for the reviewer's open assignments shown in AppHeader,
 * UserMenu, and the Curated Associations task strip.
 *
 * Uses a per-user sessionStorage SWR snapshot so signed-in reloads paint the
 * header badge, task chips, and 2-column review skeleton on frame 1 (0 CLS),
 * then silently revalidate once the auth token is ready.
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { reviewsApi } from '@/api/reviews'
import { useAuthStore } from './auth'
import { useReviewDraftsStore } from './reviewDrafts'

const CACHE_KEY = 'kgdb-reviews-cache'

interface ReviewsCacheEntry {
  userId: number
  openCount: number
  openSymbols: string[]
  batchNumber: number | null
}

function readCache(userId: number): ReviewsCacheEntry | null {
  if (typeof window === 'undefined') return null
  try {
    const raw = window.sessionStorage.getItem(CACHE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<ReviewsCacheEntry>
    if (parsed.userId !== userId || typeof parsed.openCount !== 'number') return null
    return {
      userId,
      openCount: parsed.openCount,
      openSymbols: Array.isArray(parsed.openSymbols)
        ? parsed.openSymbols.filter((s): s is string => typeof s === 'string')
        : [],
      batchNumber: typeof parsed.batchNumber === 'number' ? parsed.batchNumber : null
    }
  } catch {
    return null
  }
}

function writeCache(entry: ReviewsCacheEntry): void {
  if (typeof window === 'undefined') return
  try {
    window.sessionStorage.setItem(CACHE_KEY, JSON.stringify(entry))
  } catch {
    // Ignore private-mode / quota errors
  }
  if (typeof document !== 'undefined') {
    document.documentElement.classList.toggle('has-open-reviews', entry.openCount > 0)
  }
}

function clearCache(): void {
  if (typeof window === 'undefined') return
  try {
    window.sessionStorage.removeItem(CACHE_KEY)
  } catch {
    // Ignore storage errors
  }
  if (typeof document !== 'undefined') {
    document.documentElement.classList.remove('has-open-reviews')
  }
}

export const useReviewsStore = defineStore('reviews', () => {
  // AppHeader keeps this store alive on every page, so signing out anywhere clears the drafts
  useReviewDraftsStore()

  const openCount = ref<number>(0)
  const openSymbols = ref<string[]>([])
  const batchNumber = ref<number | null>(null)
  const loaded = ref<boolean>(false)
  const queueLoaded = ref<boolean>(false)

  const openSymbolSet = computed(() => new Set(openSymbols.value.map(s => s.toUpperCase())))

  function hydrateFromCache(userId: number | null | undefined): void {
    if (!userId) return
    const cached = readCache(userId)
    if (!cached) return
    if (!loaded.value) openCount.value = cached.openCount
    if (!queueLoaded.value && cached.openSymbols.length) {
      openSymbols.value = cached.openSymbols
      batchNumber.value = cached.batchNumber
    }
  }

  function persistCurrent(): void {
    const auth = useAuthStore()
    if (!auth.user?.id) return
    writeCache({
      userId: auth.user.id,
      openCount: openCount.value,
      openSymbols: openSymbols.value,
      batchNumber: batchNumber.value
    })
  }

  async function refreshOpenCount(): Promise<void> {
    const auth = useAuthStore()
    if (!auth.canReview) {
      if (!auth.isInitializing) reset()
      return
    }
    try {
      const count = await reviewsApi.getOpenCount()
      openCount.value = count
      loaded.value = true
      if (count === 0) {
        openSymbols.value = []
        batchNumber.value = null
        queueLoaded.value = true
        persistCurrent()
      } else if (queueLoaded.value) {
        // Keep cached open gene chips in sync after a review is submitted
        await refreshOpenQueue()
      } else {
        persistCurrent()
      }
    } catch {
      // Non-blocking header indicator; keep last known count without toasting
    }
  }

  async function refreshOpenQueue(): Promise<void> {
    const auth = useAuthStore()
    if (!auth.canReview) {
      if (!auth.isInitializing) reset()
      return
    }
    try {
      const queue = await reviewsApi.getMyQueue()
      batchNumber.value = queue.batch_number
      openSymbols.value = queue.rows.filter(r => r.state === 'assigned').map(r => r.gene_symbol)
      openCount.value = queue.open_genes
      loaded.value = true
      queueLoaded.value = true
      persistCurrent()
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
    clearCache()
  }

  return {
    openCount,
    openSymbols,
    openSymbolSet,
    batchNumber,
    loaded,
    queueLoaded,
    hydrateFromCache,
    refreshOpenCount,
    refreshOpenQueue,
    reset
  }
})
