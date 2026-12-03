export interface User {
  id: number
  email: string
  username: string
  full_name?: string | null
  orcid?: string | null
  affiliation?: string | null
  display_consent?: boolean
  clinical_groups?: string[] | null
  role: UserRole
  is_active: boolean
  last_login?: string | null
  created_at: string
  updated_at: string
}

export type UserRole = 'admin' | 'curator' | 'reviewer' | 'viewer' | 'public'

export interface LoginRequest {
  username: string
  password: string
}

export interface LoginResponse {
  access_token: string
  token_type: string
  user: User
}

export interface AuthState {
  user: User | null
  token: string | null
  isAuthenticated: boolean
}
