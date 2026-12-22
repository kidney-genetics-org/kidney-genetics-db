/**
 * One-shot Gene Curator export import (#448)
 * Admin module: functions return Promise<AxiosResponse<T>> (callers use .data)
 */

import apiClient from '@/api/client'
import type { AxiosResponse } from 'axios'

export interface ImportRow {
  curation_id: string
  gene_symbol: string
  hgnc_id: string
  entity_key: string
  record_id?: number
  reason?: string
  existing_record_id?: number
  existing_source?: string
  existing_status?: string
  fields?: string[]
  /** What Gene Curator changed since the earlier import (replaced, metadata_updated) */
  changed_fields?: string[]
}

/** A replaced record that lost a human approval */
export interface SignOffReset extends ImportRow {
  sign_off: 'human_review' | 'publication'
  /** User id */
  signed_off_by: number | null
  signed_off_at: string | null
}

export interface ImportReport {
  rows: number
  created: ImportRow[]
  already_imported: ImportRow[]
  replaced: ImportRow[]
  /** Only credit or links changed: the review state is kept */
  metadata_updated?: ImportRow[]
  /** Also listed in `replaced` */
  sign_offs_reset?: SignOffReset[]
  conflicts: ImportRow[]
  rejected: ImportRow[]
  genes_not_in_kgdb: ImportRow[]
  dropped_fields: ImportRow[]
  /** Gene-level "no primary kidney association" assessments (#535) */
  no_association_created: ImportRow[]
  no_association_replaced: ImportRow[]
  no_association_archived: ImportRow[]
}

/** Upload an export page (or a JSON list of pages); new curations are created, changed ones updated */
export const importGeneCuratorExport = (file: File): Promise<AxiosResponse<ImportReport>> => {
  const formData = new FormData()
  formData.append('file', file)
  return apiClient.post('/api/admin/gene-curator/import', formData, {
    headers: { 'Content-Type': 'multipart/form-data' }
  })
}
