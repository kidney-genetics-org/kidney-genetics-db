/**
 * Expert-reviewed gene-disease associations (#26)
 * Public reads return published records only; writes require a curator or admin.
 */

import apiClient from './client'

export const MENDELIAN_STRENGTHS = [
  'Definitive',
  'Strong',
  'Moderate',
  'Limited',
  'Disputed',
  'Refuted',
  'No Known Disease Relationship'
] as const
/** ClinGen risk-allele tiers plus Refuted association (#437) (#473); never a Mendelian class */
export const SUSCEPTIBILITY_STRENGTHS = [
  'Established association',
  'Likely association',
  'Uncertain association',
  'Refuted association'
] as const
export const EVIDENCE_STRENGTHS = [...MENDELIAN_STRENGTHS, ...SUSCEPTIBILITY_STRENGTHS] as const
export type EvidenceStrength = (typeof EVIDENCE_STRENGTHS)[number]

export const RELATIONSHIP_TYPES = ['mendelian', 'susceptibility'] as const
export type RelationshipType = (typeof RELATIONSHIP_TYPES)[number]
export const RELATIONSHIP_LABELS: Record<RelationshipType, string> = {
  mendelian: 'Mendelian gene–disease validity',
  susceptibility: 'Susceptibility (risk) association'
}
/** Tells apart two associations of one gene with the same disease (CFH and aHUS) */
export const associationKind = (r: {
  relationship_type?: RelationshipType | null
  risk_allele?: string | null
}): string =>
  r.relationship_type === 'susceptibility'
    ? ['Susceptibility', r.risk_allele].filter(Boolean).join(' · ')
    : 'Mendelian'
export const strengthsFor = (type: RelationshipType): readonly EvidenceStrength[] =>
  type === 'susceptibility' ? SUSCEPTIBILITY_STRENGTHS : MENDELIAN_STRENGTHS

/** HPO mode-of-inheritance terms accepted by the API (labels from the pinned hp.json) */
export const MOI_TERMS: Record<string, string> = {
  'HP:0000006': 'Autosomal dominant inheritance',
  'HP:0000007': 'Autosomal recessive inheritance',
  'HP:0001417': 'X-linked inheritance',
  'HP:0001419': 'X-linked recessive inheritance',
  'HP:0001423': 'X-linked dominant inheritance',
  'HP:0032113': 'Semidominant inheritance',
  'HP:0001427': 'Mitochondrial inheritance',
  'HP:0001450': 'Y-linked inheritance',
  'HP:0010984': 'Digenic inheritance',
  'HP:0001426': 'Non-Mendelian inheritance',
  'HP:0010982': 'Polygenic inheritance'
}

/** Conventional short forms for the MOI chip (full HPO label in the tooltip) */
export const MOI_ABBREVIATIONS: Record<string, string> = {
  'HP:0000006': 'AD',
  'HP:0000007': 'AR',
  'HP:0001417': 'XL',
  'HP:0001419': 'XLR',
  'HP:0001423': 'XLD',
  'HP:0032113': 'SD',
  'HP:0001427': 'MT',
  'HP:0001450': 'YL',
  'HP:0010984': 'DG',
  'HP:0001426': 'NM',
  'HP:0010982': 'PG'
}

export const SHORT_READ_NOTE =
  'Standard short-read testing can miss variants in this gene: a negative short-read result does not exclude the diagnosis.'
/** A negative short-read result does not exclude a variant in this gene (issue 439) */
export const hasShortReadLimit = (d: Diagnostics | null | undefined): boolean =>
  !!d?.detectability?.some(x => x.negative_report_does_not_exclude)

export type AssociationSource = 'kgdb' | 'gene_curator'
export const MANE_STATUSES = ['select', 'plus_clinical', 'none', 'not_checked'] as const
export const RESOURCE_TYPES = [
  'patient_organisation',
  'registry',
  'variant_database',
  'guideline',
  'other'
] as const
export const MANE_LABELS: Record<string, string> = {
  select: 'MANE Select',
  plus_clinical: 'MANE Plus Clinical',
  none: 'No MANE transcript',
  not_checked: 'MANE status not checked'
}
export const RESOURCE_LABELS: Record<string, string> = {
  patient_organisation: 'Patient organisation',
  registry: 'Registry',
  variant_database: 'Variant database',
  guideline: 'Guideline',
  other: 'Other resource'
}
export const VERIFIED_METHODS = ['fetched', 'api', 'captcha_title_only'] as const
// Gene Curator's detectability challenge and method options (KGDB methodology bundle)
export const DETECTABILITY_LABELS: Record<string, string> = {
  vntr_repeat: 'VNTR / repeat',
  pseudogene_segmental_duplication: 'Pseudogene / segmental duplication',
  gc_rich_low_coverage: 'GC-rich / low coverage',
  cnv_whole_gene_or_exon_deletion: 'CNV: whole-gene or exon deletion',
  structural_variant: 'Structural variant',
  deep_intronic: 'Deep intronic',
  mosaicism: 'Mosaicism',
  other: 'Other',
  long_read_sequencing: 'Long-read sequencing',
  specialised_caller: 'Specialised caller',
  mlpa_qpcr_array: 'MLPA / qPCR / array',
  long_range_pcr_sanger: 'Long-range PCR + Sanger',
  snapshot_minisequencing: 'SNaPshot minisequencing',
  rna_analysis: 'RNA analysis',
  genome_sequencing: 'Genome sequencing',
  ddpcr: 'ddPCR'
}
export const detectabilityLabel = (key: string): string =>
  DETECTABILITY_LABELS[key] ?? key.replaceAll('_', ' ')

export interface Scores {
  genetic?: number | null
  experimental?: number | null
  /** Susceptibility association-study points (Gene Curator import) */
  association?: number | null
  total?: number | null
}

export interface RecommendedTranscript {
  refseq: string | null
  ensembl: string | null
  mane_status: (typeof MANE_STATUSES)[number]
  legacy_transcript: string | null
  numbering_conversion: string | null
  /** Absent on records saved before issue 474 */
  verified_via?: string | null
}

export interface DetectabilityTool {
  name: string
  url: string | null
  pmid_or_doi: string | null
}

export interface Detectability {
  challenge: string
  share_of_variants: string | null
  affected_variants: string | null
  methods: string[]
  tools: DetectabilityTool[]
  negative_report_does_not_exclude: boolean
  sources: string[]
}

export interface Resource {
  type: (typeof RESOURCE_TYPES)[number]
  name: string
  url: string
  language: string | null
  audiences: string[]
  maintainer: string | null
  conflict_of_interest: string | null
  country_or_scope?: string | null
  verified: { method: (typeof VERIFIED_METHODS)[number]; date: string }
}

/** Non-scoring clinical diagnostics section (#439) */
export interface Diagnostics {
  recommended_transcript: RecommendedTranscript | null
  detectability: Detectability[]
  detectability_note?: string | null
  resources: Resource[]
}

/** Provenance and classification fields shared by records and editor input (#437) */
export interface AssociationDetails {
  relationship_type: RelationshipType
  moi: string | null
  /** Susceptibility: the named risk allele, e.g. "rs4664308 A" (part of the entity key) */
  risk_allele?: string | null
  /** Susceptibility: the curation's headline odds ratio and optional 95% CI (#482) */
  odds_ratio?: number | null
  odds_ratio_ci_low?: number | null
  odds_ratio_ci_high?: number | null
  methodology: string | null
  methodology_version: string | null
  source: AssociationSource
  external_id: string | null
  external_url: string | null
  external_curator: string | null
  external_reviewer: string | null
  scores: Scores | null
  diagnostics: Diagnostics | null
  /** Full structured Gene Curator evidence rows & score trace (imported since migration 0032) */
  evidence_data?: Record<string, unknown> | null
}
export type AssociationStatus = 'draft' | 'in_review' | 'published'
export type WorkflowAction = 'submit' | 'publish' | 'return-to-draft' | 'human-review'

/** ClinGen's classification of the entity: adopted, or cited beside our own curation */
export interface AdoptedClinGen {
  /** ClinGen CGGV assertion id */
  id: string
  classification: string
  expert_panel: string
  classified_date: string | null
  url: string
}

export interface Association extends AssociationDetails {
  id: number
  gene_id: number
  gene_symbol: string
  disease_id: string
  disease_name: string
  evidence_strength: EvidenceStrength
  citations: string[]
  evidence_summary: string | null
  /** Why the final class departs from the point model or ClinGen (kept out of the synopsis) */
  classification_rationale?: string | null
  moi_label: string | null
  adopted_clingen?: AdoptedClinGen | null
  // Software agents Gene Curator credits for the evidence (AI-assisted curation)
  ai_agents?: string[] | null
  /** Curated kidney clinical group of the entity (same keys as the HPO groups); never scores */
  clinical_group?: ClinicalGroup | null
  status: AssociationStatus
  curator_id: number
  /** A Gene Curator import no KGDB curator has edited: any curator may act on it (#448) */
  imported_unclaimed?: boolean
  /** Who approved a Gene Curator import there (#639); 'ai' awaits a KGDB human review */
  approval_kind?: 'human' | 'ai' | null
  approval_model?: string | null
  human_reviewed_at?: string | null
  human_reviewer_name?: string | null
  human_reviewer_orcid?: string | null
  human_reviewer_affiliation?: string | null
  review_state?: 'in_review' | 'changes_requested' | 'under_discussion' | null
  /** List responses only (#539): the gene's published associations */
  gene_association_count?: number | null
  /** List responses only (#539): other genes whose published susceptibility records name the
   * same risk allele, so the shared evidence is counted once */
  shared_risk_allele_genes?: string[]
  reviewer_id: number | null
  created_at: string
  updated_at: string
  submitted_at: string | null
  reviewed_at: string | null
  published_at: string | null
}

export interface AssociationInput extends Partial<AssociationDetails> {
  gene_symbol: string
  disease_id: string
  disease_name: string
  evidence_strength: EvidenceStrength
  citations: string[]
  evidence_summary?: string | null
}

export interface SourceChecked {
  source: 'clingen' | 'gencc' | 'omim' | 'hpo' | 'genereviews' | 'literature' | 'other'
  finding?: string | null
  record_ids?: string[]
  /** "PMID:123" */
  pmid?: string | null
  evidence_quote?: string | null
}

export interface NonKidneyEntity {
  disease_name: string
  mondo_id?: string | null
  mode_of_inheritance?: string | null
  note?: string | null
  /** How a kidney phenotype can still arise, e.g. "contiguous deletion with COL4A5" */
  kidney_phenotype_via?: string | null
}

/** Gene Curator found no primary kidney gene–disease association for the gene (#535).
 * Provenance fields carry the names Association uses, so the same provenance list shows them */
export interface NoAssociationAssessment extends Pick<
  Association,
  | 'methodology'
  | 'methodology_version'
  | 'source'
  | 'external_id'
  | 'external_url'
  | 'external_curator'
  | 'external_reviewer'
  | 'ai_agents'
  | 'approval_kind'
  | 'approval_model'
> {
  id: number
  gene_symbol: string
  rationale: string
  evidence_summary: string | null
  sources_checked: SourceChecked[]
  non_kidney_entities: NonKidneyEntity[]
  approved_at: string | null
  updated_at: string
}

export interface AssociationList {
  data: Association[]
  meta: { total: number; limit: number; offset: number }
  /** Public list with gene_symbol only: shown while the gene has no published association */
  no_association?: NoAssociationAssessment | null
}

export interface ListParams {
  gene_symbol?: string
  /** Gene symbol or disease ID prefix, or text in the disease name */
  q?: string
  status?: AssociationStatus
  /** Workflow only: AI-approved published records awaiting a human (#639) */
  pending_human?: boolean
  /** Only these classifications */
  evidence_strength?: string[]
  /** Sorted within each relationship type; classification "desc" is strongest first */
  sort_by?: SortKey
  sort_order?: 'asc' | 'desc'
  limit?: number
  offset?: number
}

export const SORT_KEYS = [
  'gene',
  'disease',
  'classification',
  'points',
  'published',
  'updated'
] as const
export type SortKey = (typeof SORT_KEYS)[number]

const BASE = '/api/curation/associations'
// FastAPI reads repeated keys (evidence_strength=a&evidence_strength=b), not axios' default a[]=
const paramsSerializer = { indexes: null }

export const curationApi = {
  async listPublished(params: ListParams = {}): Promise<AssociationList> {
    return (await apiClient.get<AssociationList>(`${BASE}/`, { params, paramsSerializer })).data
  },
  async listWorkflow(params: ListParams = {}): Promise<AssociationList> {
    return (await apiClient.get<AssociationList>(`${BASE}/workflow`, { params, paramsSerializer }))
      .data
  },
  async create(input: AssociationInput): Promise<Association> {
    return (await apiClient.post<Association>(`${BASE}/`, input)).data
  },
  async update(
    id: number,
    input: Partial<Omit<AssociationInput, 'gene_symbol'>>
  ): Promise<Association> {
    return (await apiClient.patch<Association>(`${BASE}/${id}`, input)).data
  },
  /** Review actions confirm the version the reviewer saw; a changed record answers 409 */
  async transition(record: Association, action: WorkflowAction): Promise<Association> {
    const body = action === 'submit' ? undefined : { expected_updated_at: record.updated_at }
    return (await apiClient.post<Association>(`${BASE}/${record.id}/${action}`, body)).data
  }
}

/** Outbound link for a MONDO/OMIM identifier (IDs and links only; no OMIM text) */
export function diseaseUrl(diseaseId: string): string {
  const [prefix, local] = diseaseId.split(':')
  return prefix === 'OMIM'
    ? `https://omim.org/entry/${local}`
    : `https://monarchinitiative.org/${diseaseId}`
}

/** Only http(s) links are rendered as anchors (the API enforces the same) */
export const isHttpUrl = (url: string | null | undefined): url is string =>
  !!url && /^https?:\/\/\S+$/.test(url)

/** A link a visitor can open: https on a public host (not a local or private dev Gene Curator) */
export const isPublicUrl = (url: string | null | undefined): url is string => {
  if (!isHttpUrl(url) || !url.startsWith('https://')) return false
  try {
    const host = new URL(url).hostname
    return !(
      /^(localhost|0\.0\.0\.0|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|\[)/.test(host) ||
      /\.(local|localhost|test)$/.test(host)
    )
  } catch {
    return false
  }
}

/** Methodology of an imported ClinGen adoption (backend ADOPTED); other records are our own curation */
export const ADOPTED_METHODOLOGY = 'ClinGen gene-disease validity (adopted)'
export const isAdoption = (r: Pick<Association, 'methodology' | 'adopted_clingen'>): boolean =>
  !!r.adopted_clingen && r.methodology === ADOPTED_METHODOLOGY

/** ClinGen classified the entity differently (a susceptibility record never uses ClinGen's scale) */
export const differsFromClinGen = (
  r: Pick<
    Association,
    'methodology' | 'adopted_clingen' | 'relationship_type' | 'evidence_strength'
  >
): boolean =>
  !!r.adopted_clingen &&
  !isAdoption(r) &&
  (r.relationship_type !== 'mendelian' ||
    r.adopted_clingen.classification.toLowerCase() !== r.evidence_strength.toLowerCase())

/** KGDB kidney clinical groups, in the HPO tie-break order */
export const CLINICAL_GROUP_LABELS: Record<string, string> = {
  complement: 'Complement',
  cakut: 'CAKUT',
  glomerulopathy: 'Glomerulopathy',
  cyst_cilio: 'Cystic/Ciliopathy',
  tubulopathy: 'Tubulopathy',
  nephrolithiasis: 'Nephrolithiasis',
  neoplasia: 'Neoplasia'
}
export const clinicalGroupLabel = (key: string): string => CLINICAL_GROUP_LABELS[key] ?? key

export interface ClinicalGroup {
  primary: string
  secondary?: string[]
  rationale?: string | null
}

/** "CAKUT · also Cystic/Ciliopathy" */
export const clinicalGroupText = (g: ClinicalGroup): string =>
  [
    clinicalGroupLabel(g.primary),
    ...(g.secondary?.length ? [`also ${g.secondary.map(clinicalGroupLabel).join(', ')}`] : [])
  ].join(' · ')
