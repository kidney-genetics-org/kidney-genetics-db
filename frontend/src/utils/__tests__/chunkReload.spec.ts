import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { isStaleChunkError, reloadForStaleChunk, trackPreloadErrors } from '@/utils/chunkReload'

const realLocation = window.location
let location: { href: string; pathname: string; search: string; hash: string }

beforeEach(() => {
  vi.useFakeTimers()
  window.sessionStorage.clear()
  location = { href: '', pathname: '/genes', search: '?q=1', hash: '' }
  vi.stubGlobal('location', location)
})

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.stubGlobal('location', realLocation)
})

const stale = () => new Error('Importing a module script failed.')

describe('stale chunk recovery', () => {
  it('recognises any error Vite reported as a preload failure', () => {
    trackPreloadErrors()
    const error = new Error('some future wording')
    expect(isStaleChunkError(error)).toBe(false)
    const event = Object.assign(new Event('vite:preloadError'), { payload: error })
    window.dispatchEvent(event)
    expect(isStaleChunkError(error)).toBe(true)
  })

  it('loads the target page, but only once per cooldown', () => {
    expect(reloadForStaleChunk(stale(), '/about')).toBe(true)
    expect(location.href).toBe('/about')

    location.href = ''
    expect(reloadForStaleChunk(stale(), '/about')).toBe(false)
    expect(location.href).toBe('')

    vi.advanceTimersByTime(30_001)
    expect(reloadForStaleChunk(stale(), '/about')).toBe(true)
  })

  it('never leaves the site', () => {
    reloadForStaleChunk(stale(), '//evil.example')
    expect(location.href).toBe('/')
  })

  it('does not reload the failing page itself when reloads cannot be counted', () => {
    vi.spyOn(window, 'sessionStorage', 'get').mockImplementation(() => {
      throw new Error('blocked')
    })
    expect(reloadForStaleChunk(stale(), '/genes?q=1')).toBe(false)
    expect(reloadForStaleChunk(stale(), '/about')).toBe(true)
  })
})
