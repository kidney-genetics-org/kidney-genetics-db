/**
 * Unified Logging Service for Kidney Genetics Database
 *
 * Provides centralized logging with privacy protection for medical/genetic data
 * Inspired by agde-frontend but adapted for kidney-genetics-db requirements
 */

import { config } from '@/config'
import { sanitizeLogEntry, sanitizeUrl } from '@/utils/logSanitizer'
import type { LogEntry, LogLevel as LogLevelType } from '@/types/log'

/**
 * Log levels constant object with literal types
 */
export const LogLevel = {
  DEBUG: 'DEBUG',
  INFO: 'INFO',
  WARN: 'WARN',
  ERROR: 'ERROR',
  CRITICAL: 'CRITICAL'
} as const

/**
 * Log level priority mapping for filtering
 */
const LOG_LEVEL_PRIORITY: Record<string, number> = {
  [LogLevel.DEBUG]: 0,
  [LogLevel.INFO]: 1,
  [LogLevel.WARN]: 2,
  [LogLevel.ERROR]: 3,
  [LogLevel.CRITICAL]: 4
}

/**
 * LocalStorage keys for configuration persistence
 */
const STORAGE_KEYS = {
  MAX_ENTRIES: 'kidney-genetics-log-max-entries',
  LOG_LEVEL: 'kidney-genetics-log-level',
  CONSOLE_ECHO: 'kidney-genetics-console-echo'
} as const

/** Minimal interface for the Pinia log store used by LogService */
interface LogStore {
  logs: LogEntry[]
  addLogEntry(_entry: LogEntry, _maxEntries?: number): void
  trimLogs(_maxEntries: number): void
  clearLogs(): void
}

/**
 * LogService - Singleton service for centralized logging
 *
 * Features:
 * - Automatic sanitization of sensitive medical/genetic data
 * - Configurable log levels
 * - LocalStorage persistence for settings
 * - Optional console echo for development
 * - Request correlation IDs
 * - Performance tracking capabilities
 */
export class LogService {
  store: LogStore | null
  consoleEcho: boolean
  maxEntries: number
  minLogLevel: string
  correlationId: string | null
  metadata: Record<string, unknown>
  private _reportQueue: Array<Record<string, unknown>> = []
  private _reportTimer: ReturnType<typeof setTimeout> | null = null
  private _reportInterval = 5000 // 5 seconds between batches
  private _maxQueueSize = 10

  constructor() {
    this.store = null
    this.consoleEcho = this.loadConsoleEchoFromStorage()
    this.maxEntries = this.loadMaxEntriesFromStorage()
    this.minLogLevel = this.loadLogLevelFromStorage()
    this.correlationId = null
    this.metadata = {}

    if (typeof window !== 'undefined') {
      window.addEventListener('beforeunload', () => {
        this._flushReportQueue()
      })
    }
  }

  /**
   * Initialize the log store (called after Pinia is available)
   */
  initStore(store: LogStore): void {
    this.store = store
    this.info('LogService initialized', {
      maxEntries: this.maxEntries,
      minLogLevel: this.minLogLevel,
      consoleEcho: this.consoleEcho
    })
  }

  /**
   * Set request correlation ID for tracking related logs
   */
  setCorrelationId(id: string): void {
    this.correlationId = id
  }

  /**
   * Clear correlation ID
   */
  clearCorrelationId(): void {
    this.correlationId = null
  }

  /**
   * Set global metadata for all logs
   */
  setMetadata(metadata: Record<string, unknown>): void {
    this.metadata = { ...this.metadata, ...metadata }
  }

  /**
   * Clear global metadata
   */
  clearMetadata(): void {
    this.metadata = {}
  }

  /**
   * Core logging method
   * @private
   */
  _log(level: LogLevelType, message: string, data: unknown = null): void {
    // Check if log level meets minimum threshold
    const levelPriority = LOG_LEVEL_PRIORITY[level] ?? 0
    const minLevelPriority = LOG_LEVEL_PRIORITY[this.minLogLevel] ?? 0
    if (levelPriority < minLevelPriority) {
      return
    }

    // Sanitize the log entry to protect sensitive data
    const sanitized = sanitizeLogEntry(message, data)

    // Create log entry
    const entry: LogEntry = {
      timestamp: new Date().toISOString(),
      level,
      message: sanitized.message,
      data: sanitized.data,
      correlationId: this.correlationId,
      metadata: this.metadata,
      url: sanitizeUrl(window.location.href),
      userAgent: navigator.userAgent
    }

    // Echo to console if enabled (development)
    if (this.consoleEcho) {
      this._consoleEcho(level, sanitized.message, sanitized.data)
    }

    // Add to store if available
    if (this.store) {
      try {
        this.store.addLogEntry(entry, this.maxEntries)
      } catch (error) {
        // Fallback to console if store fails
        console.error('Failed to add log to store:', error)
      }
    }

    // Report ERROR and CRITICAL to backend
    this._reportToBackend(entry)
  }

  /**
   * Queue an ERROR or CRITICAL log entry for backend reporting
   * @private
   */
  private _reportToBackend(entry: LogEntry): void {
    // Only report ERROR and CRITICAL to backend
    if (entry.level !== 'ERROR' && entry.level !== 'CRITICAL') return

    this._reportQueue.push({
      level: entry.level,
      message: entry.message,
      error_type:
        typeof entry.data === 'object' && entry.data !== null
          ? ((entry.data as Record<string, unknown>).error_type ??
            (entry.data as Record<string, unknown>).error ??
            undefined)
          : undefined,
      error_message:
        typeof entry.data === 'object' && entry.data !== null
          ? ((entry.data as Record<string, unknown>).error_message ??
            (entry.data as Record<string, unknown>).error ??
            undefined)
          : undefined,
      stack_trace:
        typeof entry.data === 'object' && entry.data !== null
          ? ((entry.data as Record<string, unknown>).stack ?? undefined)
          : undefined,
      url: sanitizeUrl(window.location.href),
      user_agent: navigator.userAgent,
      context: entry.data
    })

    // Trim queue if too large
    if (this._reportQueue.length > this._maxQueueSize) {
      this._reportQueue = this._reportQueue.slice(-this._maxQueueSize)
    }

    // Debounce: send batch after interval
    if (!this._reportTimer) {
      this._reportTimer = setTimeout(() => {
        this._flushReportQueue()
        this._reportTimer = null
      }, this._reportInterval)
    }
  }

  /**
   * Flush all queued backend reports using sendBeacon
   * @private
   */
  private _flushReportQueue(): void {
    if (this._reportQueue.length === 0) return

    const batch = [...this._reportQueue]
    this._reportQueue = []

    const apiBase = config.apiBaseUrl
    for (const entry of batch) {
      try {
        const blob = new Blob([JSON.stringify(entry)], { type: 'application/json' })
        navigator.sendBeacon(`${apiBase}/api/client-logs`, blob)
      } catch {
        // Silently fail — backend reporting is best-effort
      }
    }
  }

  /**
   * Echo log to console with appropriate method
   * @private
   */
  _consoleEcho(level: string, message: string, data: unknown): void {
    const prefix = `[${level}]`
    const args: unknown[] = data ? [prefix, message, data] : [prefix, message]

    switch (level) {
      case LogLevel.DEBUG:
        console.debug(...args)
        break
      case LogLevel.INFO:
        console.info(...args)
        break
      case LogLevel.WARN:
        console.warn(...args)
        break
      case LogLevel.ERROR:
      case LogLevel.CRITICAL:
        console.error(...args)
        break
      default:
        console.log(...args)
    }
  }

  /**
   * Public logging methods
   */
  debug(message: string, data: unknown = null): void {
    this._log(LogLevel.DEBUG, message, data)
  }

  info(message: string, data: unknown = null): void {
    this._log(LogLevel.INFO, message, data)
  }

  warn(message: string, data: unknown = null): void {
    this._log(LogLevel.WARN, message, data)
  }

  error(message: string, data: unknown = null): void {
    this._log(LogLevel.ERROR, message, data)
  }

  critical(message: string, data: unknown = null): void {
    this._log(LogLevel.CRITICAL, message, data)
  }

  /**
   * Performance tracking helper
   * @param operation - Operation name
   * @param startTime - Start timestamp from performance.now()
   * @param data - Additional data
   */
  logPerformance(
    operation: string,
    startTime: number,
    data: Record<string, unknown> | null = null
  ): void {
    const duration = window.performance.now() - startTime
    const level = duration > 1000 ? LogLevel.WARN : LogLevel.DEBUG

    this._log(level, `Performance: ${operation}`, {
      ...data,
      duration_ms: Math.round(duration),
      slow: duration > 1000
    })
  }

  /**
   * Log API call
   * @param method - HTTP method
   * @param url - API endpoint
   * @param status - Response status
   * @param duration - Duration in ms
   */
  logApiCall(method: string, url: string, status: number, duration: number): void {
    const level = status >= 400 ? LogLevel.ERROR : LogLevel.DEBUG
    this._log(level, `API ${method} ${url}`, {
      status,
      duration_ms: duration,
      success: status < 400
    })
  }

  /**
   * Configuration methods
   */
  setConsoleEcho(enabled: boolean): void {
    this.consoleEcho = enabled
    localStorage.setItem(STORAGE_KEYS.CONSOLE_ECHO, JSON.stringify(enabled))
  }

  setMaxEntries(maxEntries: number): void {
    this.maxEntries = maxEntries
    localStorage.setItem(STORAGE_KEYS.MAX_ENTRIES, maxEntries.toString())

    // Trim existing logs if needed
    if (this.store) {
      this.store.trimLogs(maxEntries)
    }
  }

  setMinLogLevel(level: string): void {
    if (LOG_LEVEL_PRIORITY[level] !== undefined) {
      this.minLogLevel = level
      localStorage.setItem(STORAGE_KEYS.LOG_LEVEL, level)
    }
  }

  /**
   * Storage loading methods
   * @private
   */
  loadConsoleEchoFromStorage(): boolean {
    if (typeof localStorage === 'undefined') return false
    try {
      const stored = localStorage.getItem(STORAGE_KEYS.CONSOLE_ECHO)
      if (stored !== null) {
        return JSON.parse(stored) as boolean
      }
    } catch (error) {
      console.error('Failed to load console echo setting:', error)
    }
    // Default: false (logs go to UI only, users can enable console in settings)
    return false
  }

  loadMaxEntriesFromStorage(): number {
    if (typeof localStorage === 'undefined') return import.meta.env.DEV ? 100 : 50
    try {
      const stored = localStorage.getItem(STORAGE_KEYS.MAX_ENTRIES)
      if (stored !== null) {
        const parsed = parseInt(stored, 10)
        if (!isNaN(parsed) && parsed > 0) {
          return parsed
        }
      }
    } catch (error) {
      console.error('Failed to load max entries setting:', error)
    }
    // Default: 100 in development, 50 in production
    return import.meta.env.DEV ? 100 : 50
  }

  loadLogLevelFromStorage(): string {
    if (typeof localStorage === 'undefined')
      return import.meta.env.DEV ? LogLevel.DEBUG : LogLevel.WARN
    try {
      const stored = localStorage.getItem(STORAGE_KEYS.LOG_LEVEL)
      if (stored && LOG_LEVEL_PRIORITY[stored] !== undefined) {
        return stored
      }
    } catch (error) {
      console.error('Failed to load log level setting:', error)
    }
    // Default: DEBUG in development, WARN in production
    return import.meta.env.DEV ? LogLevel.DEBUG : LogLevel.WARN
  }

  /**
   * Clear all logs
   */
  clearLogs(): void {
    if (this.store) {
      this.store.clearLogs()
    }
  }

  /**
   * Export logs as JSON object
   */
  exportLogs(): Record<string, unknown> {
    if (!this.store) {
      return { logs: [], exportedAt: new Date().toISOString() }
    }

    return {
      exportedAt: new Date().toISOString(),
      environment: import.meta.env.MODE,
      url: sanitizeUrl(window.location.href),
      userAgent: navigator.userAgent,
      configuration: {
        maxEntries: this.maxEntries,
        minLogLevel: this.minLogLevel,
        consoleEcho: this.consoleEcho
      },
      logs: this.store.logs
    }
  }
}

// Create and export singleton instance
export const logService = new LogService()

// Also export as default for convenience
export default logService
