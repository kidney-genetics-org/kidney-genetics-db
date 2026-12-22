/**
 * Backup API Composable
 * Handles all backup-related API calls with proper error handling
 */

import { ref } from 'vue'
import type { Ref } from 'vue'
import type { AxiosRequestConfig } from 'axios'
import apiClient from '@/api/client'
import { downloadBlob } from '@/api/admin/download'
import { getApiErrorMessage } from '@/utils/apiError'

/** Backup creation options */
interface BackupCreateOptions {
  description?: string
  includeLogs?: boolean
  includeCache?: boolean
  compressionLevel?: number
}

/** Restore options */
interface RestoreOptions {
  createSafetyBackup?: boolean
  runAnalyze?: boolean
}

/** Result of a restore; the later fields are absent in answers of an older backend */
interface RestoreResult {
  success: boolean
  safety_backup_id?: number | null
  /** The backup has an older schema: restart the backend to upgrade it */
  migration_required?: boolean
}

/** Backup list filter params */
interface BackupListParams {
  limit?: number
  offset?: number
  status?: string
  triggerSource?: string
  search?: string
}

/** Backup record shape returned from API */
interface BackupRecord {
  id: number
  filename: string
  [key: string]: unknown
}

/** Return type for useBackupApi */
export interface BackupApiReturn {
  loading: Ref<boolean>
  error: Ref<string | null>
  loadStats: () => Promise<unknown>
  loadBackups: (_params?: BackupListParams) => Promise<unknown>
  createBackup: (_backupData: BackupCreateOptions) => Promise<unknown>
  restoreBackup: (_backupId: number, _restoreOptions: RestoreOptions) => Promise<RestoreResult>
  downloadBackup: (_backup: BackupRecord) => Promise<boolean>
  deleteBackup: (_backupId: number) => Promise<unknown>
  cleanupOldBackups: () => Promise<unknown>
}

export function useBackupApi(): BackupApiReturn {
  const loading = ref<boolean>(false)
  const error = ref<string | null>(null)

  /**
   * Generic API request handler with auth
   */
  const apiRequest = async <T = unknown>(
    url: string,
    options: AxiosRequestConfig = {}
  ): Promise<T> => {
    try {
      // Shared client: configured base URL, current token, refresh-and-retry on 401
      const response = await apiClient.request<T>({ url, ...options })
      return response.data
    } catch (err: unknown) {
      const msg = getApiErrorMessage(err)
      error.value = msg
      throw new Error(msg, { cause: err })
    }
  }

  /**
   * Load backup statistics
   */
  const loadStats = async (): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest('/api/admin/backups/stats')
    } finally {
      loading.value = false
    }
  }

  /**
   * Load backups list with filters
   */
  const loadBackups = async (params: BackupListParams = {}): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      const queryParams = new URLSearchParams()

      if (params.limit !== undefined) queryParams.append('limit', String(params.limit))
      if (params.offset !== undefined) queryParams.append('offset', String(params.offset))
      if (params.status) queryParams.append('status', params.status)
      if (params.triggerSource) queryParams.append('trigger_source', params.triggerSource)
      if (params.search) queryParams.append('search', params.search)

      return await apiRequest(`/api/admin/backups?${queryParams}`)
    } finally {
      loading.value = false
    }
  }

  /**
   * Create a new backup
   */
  const createBackup = async (backupData: BackupCreateOptions): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest('/api/admin/backups/create', {
        method: 'POST',
        data: {
          description: backupData.description ?? '',
          include_logs: backupData.includeLogs ?? false,
          include_cache: backupData.includeCache ?? false,
          compression_level: backupData.compressionLevel ?? 6
        }
      })
    } finally {
      loading.value = false
    }
  }

  /**
   * Restore from backup
   */
  const restoreBackup = async (
    backupId: number,
    restoreOptions: RestoreOptions
  ): Promise<RestoreResult> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest<RestoreResult>(`/api/admin/backups/restore/${backupId}`, {
        method: 'POST',
        data: {
          create_safety_backup: restoreOptions.createSafetyBackup ?? true,
          run_analyze: restoreOptions.runAnalyze ?? true
        }
      })
    } finally {
      loading.value = false
    }
  }

  /**
   * Download backup file
   */
  const downloadBackup = async (backup: BackupRecord): Promise<boolean> => {
    loading.value = true
    error.value = null
    try {
      const response = await downloadBlob(`/api/admin/backups/${backup.id}/download`)

      const url = URL.createObjectURL(response.data)
      const a = document.createElement('a')
      a.href = url
      a.download = backup.filename
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(url)

      return true
    } finally {
      loading.value = false
    }
  }

  /**
   * Delete a backup
   */
  const deleteBackup = async (backupId: number): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest(`/api/admin/backups/${backupId}`, {
        method: 'DELETE'
      })
    } finally {
      loading.value = false
    }
  }

  /**
   * Cleanup old backups
   */
  const cleanupOldBackups = async (): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest('/api/admin/backups/cleanup', {
        method: 'POST'
      })
    } finally {
      loading.value = false
    }
  }

  return {
    // State
    loading,
    error,

    // Methods
    loadStats,
    loadBackups,
    createBackup,
    restoreBackup,
    downloadBackup,
    deleteBackup,
    cleanupOldBackups
  }
}
