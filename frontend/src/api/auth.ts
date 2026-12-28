/**
 * Authentication API endpoints
 */

import apiClient from './client'
import type { User } from '@/types/auth'

/** Response from login endpoint (refresh_token is now in HttpOnly cookie) */
export interface LoginResponse {
  access_token: string
  token_type: string
  user?: User
}

/** Response from token refresh endpoint */
export interface RefreshResponse {
  access_token: string
  token_type: string
}

/**
 * Login with username/email and password
 */
export const login = async (username: string, password: string): Promise<LoginResponse> => {
  // Use URLSearchParams for OAuth2 password flow
  const formData = new URLSearchParams()
  formData.append('username', username)
  formData.append('password', password)
  formData.append('grant_type', 'password')

  const response = await apiClient.post<LoginResponse>('/api/auth/login', formData, {
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded'
    },
    withCredentials: true
  })

  return response.data
}

/**
 * Logout current user
 */
export const logout = async (): Promise<void> => {
  try {
    await apiClient.post('/api/auth/logout', {})
  } catch (error) {
    // Logout anyway even if request fails
    window.logService.error('Logout request failed:', error)
  }
}

/**
 * Get current user information
 */
export const getCurrentUser = async (): Promise<User> => {
  const response = await apiClient.get<User>('/api/auth/me')

  return response.data
}

/**
 * Update the current user's public credit preferences (ORCID, affiliation, consent)
 */
export const updateProfile = async (updates: {
  orcid?: string | null
  affiliation?: string | null
  display_consent?: boolean
}): Promise<User> => {
  const response = await apiClient.patch<User>('/api/auth/me', updates)

  return response.data
}

/**
 * Refresh access token using HttpOnly cookie
 */
export const refreshToken = async (): Promise<RefreshResponse> => {
  const response = await apiClient.post<RefreshResponse>(
    '/api/auth/refresh',
    {},
    {
      withCredentials: true,
      headers: { 'X-Requested-With': 'XMLHttpRequest' }
    }
  )

  return response.data
}

/**
 * Request password reset
 */
export const requestPasswordReset = async (email: string): Promise<{ detail: string }> => {
  const response = await apiClient.post<{ detail: string }>('/api/auth/forgot-password', {
    email
  })

  return response.data
}

/**
 * Reset password with token
 */
export const resetPassword = async (
  token: string,
  newPassword: string
): Promise<{ detail: string }> => {
  const response = await apiClient.post<{ detail: string }>('/api/auth/reset-password', {
    token,
    new_password: newPassword
  })

  return response.data
}

/**
 * Change password for current user
 */
export const changePassword = async (
  currentPassword: string,
  newPassword: string
): Promise<{ detail: string }> => {
  const response = await apiClient.post<{ detail: string }>('/api/auth/change-password', {
    current_password: currentPassword,
    new_password: newPassword
  })

  return response.data
}

// Admin endpoints

/**
 * Register new user (admin only)
 */
export const registerUser = async (userData: Record<string, unknown>): Promise<User> => {
  const response = await apiClient.post<User>('/api/auth/register', userData)

  return response.data
}

/**
 * Get all users (admin only)
 */
export const getAllUsers = async (): Promise<User[]> => {
  const response = await apiClient.get<User[]>('/api/auth/users')

  return response.data
}

/**
 * Update user (admin only)
 */
export const updateUser = async (userId: number, updates: Partial<User>): Promise<User> => {
  const response = await apiClient.put<User>(`/api/auth/users/${userId}`, updates)

  return response.data
}

/**
 * Email an account a new set-password link (admin only); without email the link comes back
 */
export const resendInvite = async (
  userId: number
): Promise<{ email: string; invite_url: string | null }> => {
  const response = await apiClient.post<{ email: string; invite_url: string | null }>(
    `/api/auth/users/${userId}/invite`
  )

  return response.data
}

/**
 * Delete user (admin only)
 */
export const deleteUser = async (userId: number): Promise<{ detail: string }> => {
  const response = await apiClient.delete<{ detail: string }>(`/api/auth/users/${userId}`)

  return response.data
}

export interface OAuthProviderInfo {
  id: string
  name: string
  authorize_url: string
}

export interface LinkedIdentity {
  provider: string
  subject: string
  email: string | null
  linked_at: string
  external_metadata: Record<string, unknown> | null
}

/** List enabled federated sign-in providers (public). */
export const getOAuthProviders = async (): Promise<OAuthProviderInfo[]> => {
  const response = await apiClient.get<{ providers: OAuthProviderInfo[] }>(
    '/api/auth/oauth/providers'
  )
  return response.data.providers
}

/** Exchange a short-lived one-time OAuth handoff code for KGDB JWT tokens. */
export const exchangeOAuthCode = async (code: string): Promise<LoginResponse> => {
  const response = await apiClient.post<LoginResponse>(
    '/api/auth/oauth/exchange',
    { code },
    { withCredentials: true }
  )
  return response.data
}

/** List linked external accounts for the signed-in user. */
export const getLinkedIdentities = async (): Promise<LinkedIdentity[]> => {
  const response = await apiClient.get<LinkedIdentity[]>('/api/auth/oauth/identities')
  return response.data
}

/**
 * Start linking the signed-in account to Gene Curator. The transaction travels in an HttpOnly
 * cookie, never in the URL; send the browser to the returned authorization page.
 */
export const startGeneCuratorLink = async (next: string): Promise<string> => {
  const response = await apiClient.post<{ authorization_url: string }>(
    '/api/auth/oauth/gene-curator/link',
    { next }
  )
  return response.data.authorization_url
}

/** Unlink an external identity provider from the signed-in user. */
export const unlinkIdentity = async (provider: string): Promise<void> => {
  await apiClient.delete(`/api/auth/oauth/identities/${encodeURIComponent(provider)}`)
}

export default {
  login,
  logout,
  getCurrentUser,
  updateProfile,
  refreshToken,
  requestPasswordReset,
  resetPassword,
  changePassword,
  registerUser,
  getAllUsers,
  updateUser,
  deleteUser,
  getOAuthProviders,
  exchangeOAuthCode,
  getLinkedIdentities,
  startGeneCuratorLink,
  unlinkIdentity
}
