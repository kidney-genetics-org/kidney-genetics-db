import type { EvidenceData } from './evidence'

/** Attributes of a gene resource in GET /api/genes/ and /api/genes/{symbol} */
export interface Gene {
  id: number
  hgnc_id: string
  approved_symbol: string
  aliases: string[]
  evidence_count: number | null
  evidence_score: number | null
  evidence_tier: string | null
  evidence_group: string | null
  sources: string[]
  /** HPO renal-neoplasia clinical group (#447) */
  renal_neoplasia?: boolean
  created_at: string | null
  updated_at: string | null
}

export interface GeneDetail extends Gene {
  annotations: Record<string, unknown>
  evidence_sources: EvidenceSource[]
}

export interface EvidenceSource {
  source_name: string
  source_data: EvidenceData
  last_updated: string | null
}

export interface GeneListParams {
  page?: number
  perPage?: number
  search?: string
  minScore?: number | null
  maxScore?: number | null
  minCount?: number | null
  maxCount?: number | null
  source?: string | null
  tiers?: string[] | null
  sortBy?: string | null
  sortDesc?: boolean
  hideZeroScores?: boolean
  /** true: only renal-neoplasia genes; false: exclude them; null: all (#447) */
  renalNeoplasia?: boolean | null
}
