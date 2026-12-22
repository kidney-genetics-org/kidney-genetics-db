/**
 * Settings API Composable
 * Handles all settings-related API calls with proper error handling
 */

import { ref } from 'vue'
import type { Ref } from 'vue'
import type { AxiosRequestConfig } from 'axios'
import apiClient from '@/api/client'
import { getApiErrorMessage } from '@/utils/apiError'

/** Load settings filter params */
interface SettingsListParams {
  category?: string
  limit?: number
  offset?: number
}

/** Return type for useSettingsApi */
export interface SettingsApiReturn {
  loading: Ref<boolean>
  error: Ref<string | null>
  loadSettings: (_params?: SettingsListParams) => Promise<unknown>
  loadCategories: () => Promise<unknown>
  loadStats: () => Promise<unknown>
  updateSetting: (
    _settingId: number | string,
    _value: unknown,
    _changeReason?: string | null
  ) => Promise<unknown>
  getSettingHistory: (_settingId: number | string, _limit?: number) => Promise<unknown>
  getAllAuditHistory: (_limit?: number) => Promise<unknown>
}

export function useSettingsApi(): SettingsApiReturn {
  const loading = ref<boolean>(false)
  const error = ref<string | null>(null)

  /**
   * Generic API request handler with auth
   */
  const apiRequest = async (url: string, options: AxiosRequestConfig = {}): Promise<unknown> => {
    try {
      // Shared client: configured base URL, current token, refresh-and-retry on 401
      const response = await apiClient.request({ url, ...options })
      return response.data
    } catch (err: unknown) {
      const msg = getApiErrorMessage(err)
      error.value = msg
      throw new Error(msg, { cause: err })
    }
  }

  /**
   * Load all settings with optional filters
   */
  const loadSettings = async (params: SettingsListParams = {}): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      const queryParams = new URLSearchParams()

      if (params.category) queryParams.append('category', params.category)
      if (params.limit !== undefined) queryParams.append('limit', String(params.limit))
      if (params.offset !== undefined) queryParams.append('offset', String(params.offset))

      // CRITICAL: Trailing slash is required to prevent FastAPI 307 redirect
      // Without trailing slash: /api/admin/settings?query → redirects to /api/admin/settings/?query
      // The redirect causes browsers to drop the Authorization header (security feature)
      // This creates inconsistency with other endpoints but is necessary until backend routing is standardized
      return await apiRequest(`/api/admin/settings/?${queryParams}`)
    } finally {
      loading.value = false
    }
  }

  /**
   * Load setting categories with counts
   */
  const loadCategories = async (): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest('/api/admin/settings/categories')
    } finally {
      loading.value = false
    }
  }

  /**
   * Load settings statistics
   */
  const loadStats = async (): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest('/api/admin/settings/stats')
    } finally {
      loading.value = false
    }
  }

  /**
   * Update a setting value
   */
  const updateSetting = async (
    settingId: number | string,
    value: unknown,
    changeReason: string | null = null
  ): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      return await apiRequest(`/api/admin/settings/${settingId}`, {
        method: 'PUT',
        data: {
          value,
          change_reason: changeReason
        }
      })
    } finally {
      loading.value = false
    }
  }

  /**
   * Get audit history for a specific setting
   */
  const getSettingHistory = async (settingId: number | string, limit = 50): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      const queryParams = new URLSearchParams()
      if (limit) queryParams.append('limit', String(limit))

      return await apiRequest(`/api/admin/settings/${settingId}/history?${queryParams}`)
    } finally {
      loading.value = false
    }
  }

  /**
   * Get all audit history
   */
  const getAllAuditHistory = async (limit = 100): Promise<unknown> => {
    loading.value = true
    error.value = null
    try {
      const queryParams = new URLSearchParams()
      if (limit) queryParams.append('limit', String(limit))

      return await apiRequest(`/api/admin/settings/audit/all?${queryParams}`)
    } finally {
      loading.value = false
    }
  }

  return {
    // State
    loading,
    error,

    // Methods
    loadSettings,
    loadCategories,
    loadStats,
    updateSetting,
    getSettingHistory,
    getAllAuditHistory
  }
}
