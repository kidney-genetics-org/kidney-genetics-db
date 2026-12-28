/**
 * Recovery from stale chunks: after a deploy, open tabs still link to hashed files that are gone.
 * Loading the target page from the server gets the current build.
 */

import { safeRedirectPath } from '@/router'

export const CHUNK_RELOAD_KEY = 'kgdb:chunk-reload'
const CHUNK_RELOAD_COOLDOWN_MS = 30_000

// Browsers word a failed import() differently; the last one is Vite's own CSS preload error
const CHUNK_ERROR_MESSAGES = [
  'Failed to fetch dynamically imported module', // Chrome, Edge
  'error loading dynamically imported module', // Firefox
  'Importing a module script failed', // Safari
  'Unable to preload CSS'
]

const preloadErrors = new WeakSet<Error>()

/** Remember errors Vite reports as failed chunk loads, whatever their wording */
export function trackPreloadErrors(): void {
  window.addEventListener('vite:preloadError', event => {
    if (event.payload instanceof Error) preloadErrors.add(event.payload)
  })
}

export function isStaleChunkError(error: Error): boolean {
  return preloadErrors.has(error) || CHUNK_ERROR_MESSAGES.some(text => error.message.includes(text))
}

/** One reload per cooldown, so a chunk that stays broken cannot cause a reload loop */
function mayReload(path: string): boolean {
  try {
    const lastReload = Number(window.sessionStorage.getItem(CHUNK_RELOAD_KEY) || '0')
    if (Date.now() - lastReload < CHUNK_RELOAD_COOLDOWN_MS) return false
    window.sessionStorage.setItem(CHUNK_RELOAD_KEY, String(Date.now()))
    return true
  } catch {
    // No storage to count reloads: only leave for another page, never reload the failing one
    const { pathname, search, hash } = window.location
    return path !== `${pathname}${search}${hash}`
  }
}

/** Load `fullPath` from the server if `error` is a stale chunk. Returns whether it did. */
export function reloadForStaleChunk(error: Error, fullPath: string): boolean {
  const path = safeRedirectPath(fullPath)
  if (!isStaleChunkError(error) || !mayReload(path)) return false
  window.location.href = path
  return true
}
