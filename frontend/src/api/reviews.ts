/**
 * Expert review API client (Phase 0): reviewer queue, submission, and admin management.
 */

import apiClient from './client'
import type { EvidenceStrength } from './curation'

export type ReviewState = 'in_review' | 'changes_requested' | 'under_discussion'
export type ReviewDecision =
  'release' | 'release_minor_edits' | 'do_not_release' | 'outside_expertise'
export type AssignmentState = 'assigned' | 'completed' | 'declined'

export interface ReviewChecks {
  entity: boolean
  lumping_splitting: boolean
  evidence: boolean
  classification: boolean
  kidney_phenotype: boolean
  summary: boolean
}

export const REVIEW_CHECK_ITEMS: ReadonlyArray<{
  key: keyof ReviewChecks
  label: string
  help: string
}> = [
  {
    key: 'entity',
    label: 'Gene, disease (MONDO) and mode of inheritance are right',
    help: 'Confirm the HGNC gene symbol, MONDO disease entity, and mode of inheritance match the curated evidence.'
  },
  {
    key: 'lumping_splitting',
    label: 'Lumping or splitting decision fits',
    help: 'Verify the precuration Lumping & splitting card: same mechanism + overlapping spectrum → Lump; distinct mechanism, inheritance, or clinical entity → Split.'
  },
  {
    key: 'evidence',
    label: 'Evidence rows and points are right',
    help: 'Check that genetic and experimental rows match the cited papers, avoid double-counting, and follow ClinGen SOP point caps.'
  },
  {
    key: 'classification',
    label: 'The class is right',
    help: 'Verify the final validity classification matches the total evidence points, replication over time, and any contradictory evidence.'
  },
  {
    key: 'kidney_phenotype',
    label: 'The kidney phenotype is clear',
    help: 'Confirm that kidney manifestations are genuinely driven by this gene rather than incidental or secondary findings.'
  },
  {
    key: 'summary',
    label: 'The summary text is accurate',
    help: 'Ensure the synopsis accurately summarizes the scored cases, functional data, and clinical spectrum without overstating.'
  }
]

export const QUICK_COMMENT_TEMPLATES: readonly string[] = [
  'Check gnomAD AF',
  'Revisit lumping/splitting',
  'Missing recent PMID',
  'Wrong MOI or zygosity',
  'Verify kidney phenotype'
]

/** Exact 0–10 agreement anchor text from the Phase 0 design spec */
export const SCORE_ANCHORS: readonly string[] = [
  'Wrong entity, or no kidney association',
  'Class wrong by two or more steps',
  'Class wrong by two or more steps',
  'Class wrong by two or more steps',
  'Class off by one step, or entity definition questionable',
  'Class off by one step, or entity definition questionable',
  'Same class; substantive evidence or point corrections needed before release',
  'Same class; acceptable for release with minor evidence notes',
  'Agree; cosmetic or citation edits only',
  'Agree; cosmetic or citation edits only',
  'Fully agree, nothing to change'
]

export const CLINICAL_GROUP_LABELS: Record<string, string> = {
  cyst_cilio: 'Cystic and ciliopathy',
  tubulopathy: 'Tubulopathy',
  glomerulopathy: 'Glomerulopathy',
  cakut: 'CAKUT',
  complement: 'Complement',
  nephrolithiasis: 'Nephrolithiasis',
  neoplasia: 'Neoplasia'
}

export const CLINICAL_GROUP_KEYS = [
  'cyst_cilio',
  'tubulopathy',
  'glomerulopathy',
  'cakut',
  'complement',
  'nephrolithiasis',
  'neoplasia'
] as const

export interface QueueAssociationItem {
  association_id: number
  disease_id: string
  disease_name: string
  evidence_strength: EvidenceStrength | string
  approval_kind?: 'human' | 'ai' | null
  approval_model?: string | null
  human_reviewed_at?: string | null
  human_reviewer_name?: string | null
  review_state?: ReviewState | null
  your_score?: number | null
  your_decision?: ReviewDecision | null
}

export interface QueueGeneRow {
  assignment_id: number
  gene_id: number
  gene_symbol: string
  state: AssignmentState
  assigned_at: string
  due_at: string
  completed_at?: string | null
  associations: QueueAssociationItem[]
}

export interface MyQueueResponse {
  batch_number: number | null
  clinical_group: string | null
  total_genes: number
  done_genes: number
  open_genes: number
  can_pull_next: boolean
  available_groups: string[]
  rows: QueueGeneRow[]
}

export interface BatchAssignResponse {
  batch_number: number
  clinical_group: string
  reviewer_id: number
  reviewer_name: string
  assigned_count: number
  gene_symbols: string[]
  due_at: string
}

export interface ExistingReviewSummary {
  id: number
  association_id: number
  checks: ReviewChecks
  score: number | null
  decision: ReviewDecision
  comment: string | null
  created_at: string
}

export interface GeneReviewContext {
  assigned: boolean
  assignment_id: number | null
  batch_number: number | null
  batch_position: number | null
  batch_total: number | null
  clinical_group: string | null
  assignment_state: AssignmentState | null
  next_gene_symbol?: string | null
  reviews_by_association: Record<number, ExistingReviewSummary>
}

export interface SubmitReviewInput {
  expected_updated_at: string
  checks: ReviewChecks
  score: number | null
  decision: ReviewDecision
  comment?: string | null
  time_spent_seconds?: number | null
}

export interface SubmittedReviewResponse {
  id: number
  association_id: number
  assignment_id: number | null
  score: number | null
  decision: ReviewDecision
  comment: string | null
  checks: ReviewChecks
  time_spent_seconds: number | null
  created_at: string
  association_updated_at: string
  review_state: ReviewState | null
  human_reviewed_at: string | null
  assignment_state: AssignmentState
}

export interface AdminReviewStats {
  total_ai_associations: number
  total_ai_genes: number
  human_reviewed: number
  under_discussion: number
  open_batches: number
  open_genes: number
}

export interface NeedsAttentionItem {
  association_id: number
  gene_symbol: string
  disease_id: string
  disease_name: string
  external_url?: string | null
  approval_kind?: 'human' | 'ai' | null
  approval_model?: string | null
  human_reviewed_at?: string | null
  human_reviewer_name?: string | null
  review_state: ReviewState
  score: number | null
  reviewer_name: string | null
  comment: string | null
  reviewed_at: string | null
}

export interface AdminGroupRow {
  clinical_group: string
  reviewers: string[]
  records: number
  genes: number
  released: number
  open_batches: number
  unassigned_genes: number
}

export interface AdminReviewOverview {
  stats: AdminReviewStats
  needs_attention: NeedsAttentionItem[]
  groups: AdminGroupRow[]
}

export type GeneCuratorRole = 'reviewer' | 'curator' | 'viewer'

export interface InviteReviewerInput {
  full_name: string
  email: string
  orcid?: string | null
  affiliation?: string | null
  clinical_groups: string[]
  provision_gene_curator?: boolean
  gene_curator_role?: GeneCuratorRole
}

export interface InviteReviewerResponse {
  user_id: number
  email: string
  username: string
  full_name: string | null
  role: string
  orcid: string | null
  affiliation: string | null
  clinical_groups: string[]
  created: boolean
  invite_url: string | null
  gene_curator_status?: string | null
  gene_curator_user_id?: string | null
  gene_curator_setup_url?: string | null
  gene_curator_detail?: string | null
}

export interface FederationStatus {
  oauth_enabled: boolean
  provisioning_enabled: boolean
  comment_sync_enabled: boolean
  gene_curator_url: string | null
}

export interface ProvisionGeneCuratorResponse {
  user_id: number
  status: string
  gc_user_id: string | null
  created: boolean
  setup_url: string | null
  detail: string | null
}

export type ReviewCommentStatus = 'open' | 'resolved'

export interface ReviewCommentItem {
  id: number
  association_id: number
  parent_id: number | null
  anchor_path: string | null
  author_id: number
  author_name: string
  author_role: string
  body: string
  status: ReviewCommentStatus
  external_comment_id: string | null
  can_edit: boolean
  created_at: string
  updated_at: string
}

/** Extract human-readable error messages across KGDB's FastAPI + domain exception shapes. */
export function extractReviewApiError(err: unknown, fallback: string): string {
  const data = (
    err as {
      response?: {
        data?: {
          detail?: string | Array<{ msg?: string }>
          error?: { message?: string; detail?: string }
        }
      }
    }
  )?.response?.data
  if (typeof data?.error?.message === 'string' && data.error.message.trim()) {
    return data.error.message
  }
  if (typeof data?.error?.detail === 'string' && data.error.detail.trim()) {
    return data.error.detail
  }
  if (typeof data?.detail === 'string' && data.detail.trim()) {
    return data.detail
  }
  if (Array.isArray(data?.detail) && typeof data.detail[0]?.msg === 'string') {
    return data.detail[0].msg
  }
  return fallback
}

export const reviewsApi = {
  async getMyQueue(): Promise<MyQueueResponse> {
    return (await apiClient.get<MyQueueResponse>('/api/reviews/my-queue')).data
  },

  async getOpenCount(): Promise<number> {
    const res = await apiClient.get<{ open_genes: number }>('/api/reviews/my-queue/count')
    return res.data.open_genes
  },

  async pullNextBatch(clinicalGroup?: string): Promise<BatchAssignResponse> {
    const body = clinicalGroup ? { clinical_group: clinicalGroup } : {}
    return (await apiClient.post<BatchAssignResponse>('/api/reviews/batches/pull', body)).data
  },

  async getGeneContext(symbol: string): Promise<GeneReviewContext> {
    return (
      await apiClient.get<GeneReviewContext>(`/api/reviews/genes/${encodeURIComponent(symbol)}`)
    ).data
  },

  async submitReview(
    associationId: number,
    input: SubmitReviewInput
  ): Promise<SubmittedReviewResponse> {
    return (
      await apiClient.post<SubmittedReviewResponse>(
        `/api/reviews/associations/${associationId}`,
        input
      )
    ).data
  },

  async getAdminOverview(): Promise<AdminReviewOverview> {
    return (await apiClient.get<AdminReviewOverview>('/api/admin/reviews/overview')).data
  },

  async assignNextBatch(clinicalGroup: string): Promise<BatchAssignResponse> {
    return (
      await apiClient.post<BatchAssignResponse>(
        `/api/admin/reviews/groups/${encodeURIComponent(clinicalGroup)}/assign-next-batch`
      )
    ).data
  },

  async inviteReviewer(input: InviteReviewerInput): Promise<InviteReviewerResponse> {
    return (await apiClient.post<InviteReviewerResponse>('/api/admin/reviews/invite', input)).data
  },

  async getFederationStatus(): Promise<FederationStatus> {
    return (await apiClient.get<FederationStatus>('/api/admin/reviews/federation-status')).data
  },

  async provisionGeneCurator(
    userId: number,
    role: GeneCuratorRole = 'reviewer',
    autoAccept = true
  ): Promise<ProvisionGeneCuratorResponse> {
    return (
      await apiClient.post<ProvisionGeneCuratorResponse>(
        `/api/admin/reviews/users/${userId}/provision-gene-curator`,
        { role, auto_accept: autoAccept }
      )
    ).data
  },

  async listComments(associationId: number): Promise<ReviewCommentItem[]> {
    return (
      await apiClient.get<ReviewCommentItem[]>(
        `/api/reviews/associations/${associationId}/comments`
      )
    ).data
  },

  async createComment(
    associationId: number,
    input: { body: string; anchor_path?: string | null; parent_id?: number | null }
  ): Promise<ReviewCommentItem> {
    return (
      await apiClient.post<ReviewCommentItem>(
        `/api/reviews/associations/${associationId}/comments`,
        input
      )
    ).data
  },

  async updateComment(
    commentId: number,
    input: { body?: string; status?: ReviewCommentStatus }
  ): Promise<ReviewCommentItem> {
    return (await apiClient.patch<ReviewCommentItem>(`/api/reviews/comments/${commentId}`, input))
      .data
  }
}
