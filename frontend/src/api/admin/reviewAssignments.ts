/**
 * Open expert-review assignments (admin): list them, and take a gene back from its reviewer.
 * Admin module: functions return Promise<AxiosResponse<T>> (callers use .data)
 */

import apiClient from '@/api/client'
import type { BatchAssignResponse } from '@/api/reviews'
import type { AxiosResponse } from 'axios'

export interface OpenAssignment {
  assignment_id: number
  gene_symbol: string
  reviewer_id: number
  reviewer_name: string
  /** False: the reviewer is deactivated or has no reviewing role */
  reviewer_eligible: boolean
  batch_number: number
  clinical_group: string
  assigned_at: string
  due_at: string
  overdue: boolean
}

export interface ReleaseAssignmentInput {
  /** Reviewer who takes the gene over; without one it returns to the pool */
  reassign_to?: number
  /** Days the new reviewer gets (1 to 90, default 21) */
  due_days?: number
}

export interface ReleasedAssignment {
  assignment_id: number
  gene_symbol: string
  previous_reviewer_id: number
  previous_reviewer_name: string
  released_associations: number
  new_batch: BatchAssignResponse | null
}

/** Every open assignment, the longest-due first */
export const listOpenAssignments = (): Promise<AxiosResponse<OpenAssignment[]>> =>
  apiClient.get('/api/admin/reviews/assignments')

/** Return a gene to the pool, or give it to another reviewer */
export const releaseAssignment = (
  assignmentId: number,
  input: ReleaseAssignmentInput = {}
): Promise<AxiosResponse<ReleasedAssignment>> =>
  apiClient.post(`/api/admin/reviews/assignments/${assignmentId}/release`, input)
