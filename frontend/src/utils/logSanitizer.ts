/**
 * Log Sanitization Utility for Kidney Genetics Database
 *
 * Provides privacy protection for sensitive medical and genetic data in logs
 * Specifically designed for kidney disease genetic research data
 */

import type { LogEntry } from '@/types/log'

/**
 * Sensitive keys that should be redacted from logs
 * Includes medical, genetic, and patient-specific patterns
 */
const SENSITIVE_KEYS: string[] = [
  // Patient identifiers
  'patientname',
  'firstname',
  'lastname',
  'fullname',
  'name',
  'dob',
  'dateofbirth',
  'birthdate',
  'mrn',
  'medicalnumber',
  'medicalrecordnumber',
  'patientid',
  'patient_id',
  'subject_id',
  'email',
  'emailaddress',
  'phone',
  'phonenumber',
  'telephone',
  'address',
  'streetaddress',
  'homeaddress',
  'ssn',
  'socialsecurity',
  'socialsecuritynumber',

  // Authentication and security
  'token',
  'accesstoken',
  'authtoken',
  'jwt',
  'password',
  'passwd',
  'pwd',
  'key',
  'apikey',
  'api_key',
  'secretkey',
  'secret_key',
  'privatekey',
  'private_key',
  'secret',
  'apisecret',
  'api_secret',
  'authorization',
  'bearer',
  'credential',
  'credentials',

  // Medical information
  'diagnosis',
  'diagnoses',
  'condition',
  'conditions',
  'symptom',
  'symptoms',
  'phenotype',
  'phenotypes',
  'medication',
  'medications',
  'prescription',
  'prescriptions',
  'drug',
  'drugs',
  'allergy',
  'allergies',
  'treatment',
  'treatments',
  'procedure',
  'procedures',
  'kidney_disease',
  'renal_disease',
  'nephropathy',
  'dialysis',
  'transplant',

  // Genetic data
  'variant',
  'variants',
  'mutation',
  'mutations',
  'genotype',
  'genotypes',
  'chromosome',
  'chromosomes',
  'dna',
  'rna',
  'hgvs',
  'hgvs_notation',
  'genomic',
  'genomic_position',
  'transcript',
  'transcripts',
  'allele',
  'alleles',
  'nucleotide',
  'amino_acid',
  'protein_change',
  'cdna_change',
  'exon',
  'intron',
  'snp',
  'cnv',
  'deletion',
  'insertion',
  'duplication',
  'frameshift'
]

/**
 * Regex patterns for sensitive values
 */
const SENSITIVE_VALUE_PATTERNS: RegExp[] = [
  // Email patterns
  /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b/g,

  // Phone numbers: international (+49 30 450 1234), US (415-555-0123), national with a
  // leading zero (030 4501234) and bare runs of 10+ digits. Shorter or attached numbers
  // stay: status codes, line:column, dates and identifiers such as HGNC:9008.
  /(?<!\w)\+\d(?:[\s().\-/]{0,2}\d){6,14}(?!\w)/g,
  /(?<![\w:./-])(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\w)/g,
  /(?<![\w:./-])0\d{2,4}[\s/-]\d{3,9}(?:[\s-]\d{2,8})*(?!\w)/g,
  /(?<![\w:./=-])\d{10,15}(?!\w)/g,

  // SSN patterns (not positions such as 1:155234567)
  /(?<![\w:.])\d{3}-?\d{2}-?\d{4}\b/g,

  // Credit card patterns
  /\b\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}\b/g,

  // JWT and similar three-part tokens; short parts are host names, file names and versions
  /\beyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?/g,
  /\b[\w-]{16,}\.[\w-]{16,}\.[\w-]{16,}\b/g,

  // API key patterns (common formats)
  /\b[A-Za-z0-9]{32,}\b/g,

  // HGVS notation for genetic variants (DNA)
  /\bc\.\d+[ACGT]>[ACGT]\b/g,
  /\bc\.\d+_\d+del[ACGT]*\b/g,
  /\bc\.\d+_\d+ins[ACGT]+\b/g,
  /\bc\.\d+_\d+dup[ACGT]*\b/g,
  /\bc\.\d+[+-]\d+[ACGT]>[ACGT]\b/g,

  // HGVS notation for genetic variants (Protein)
  /\bp\.[A-Z][a-z]{2}\d+[A-Z][a-z]{2}\b/g,
  /\bp\.[A-Z][a-z]{2}\d+\*/g,
  /\bp\.[A-Z][a-z]{2}\d+fs/g,
  /\bp\.[A-Z][a-z]{2}\d+del/g,
  /\bp\.[A-Z][a-z]{2}\d+_[A-Z][a-z]{2}\d+/g,

  // Genomic coordinates
  /\bchr\d{1,2}:\d+-\d+\b/g,
  /\bchrX:\d+-\d+\b/g,
  /\bchrY:\d+-\d+\b/g,

  // RefSeq identifiers (might contain patient-specific data)
  /\bNM_\d+\.\d+\b/g,
  /\bNP_\d+\.\d+\b/g,
  /\bNG_\d+\.\d+\b/g,

  // Medical Record Numbers (various formats); ClinVar accessions look alike but are public
  /\b(?![VRS]CV\d)[A-Z]{2,3}\d{6,10}\b/g,
  /\b\d{3}-\d{2}-\d{4}\b/g
]

/**
 * Genetic-specific patterns for kidney disease research
 */
const GENETIC_PATTERNS = {
  // Common kidney disease genes that might appear with patient data
  sensitiveGenes: [
    'PKD1',
    'PKD2',
    'PKHD1',
    'COL4A3',
    'COL4A4',
    'COL4A5',
    'NPHS1',
    'NPHS2',
    'WT1',
    'LAMB2',
    'PLCE1'
  ],

  // Patterns that might reveal patient genetic information
  isGeneticIdentifier: (str: string): boolean => {
    const patterns = [
      /^rs\d+$/i, // SNP IDs
      /^g\.\d+/, // Genomic notation
      /^m\.\d+/, // Mitochondrial notation
      /^n\.\d+/ // Non-coding notation
    ]
    return patterns.some(pattern => pattern.test(str))
  }
}

/**
 * Sanitizes an object for logging by redacting sensitive information
 *
 * @param obj - The object to sanitize
 * @param maxDepth - Maximum recursion depth
 * @returns Sanitized copy of the object
 */
export function sanitizeForLogging(obj: unknown, maxDepth = 5): unknown {
  // Handle max depth
  if (maxDepth <= 0) {
    return '[MAX_DEPTH_EXCEEDED]'
  }

  // Handle null/undefined
  if (obj === null || obj === undefined) {
    return obj
  }

  // Handle primitives
  if (typeof obj !== 'object') {
    return sanitizeValue(obj as string | number | boolean)
  }

  // Handle Error instances before Object.entries (Error properties are non-enumerable)
  if (obj instanceof Error) {
    return {
      name: sanitizeValue(obj.name),
      message: sanitizeValue(obj.message),
      ...(obj.stack ? { stack: sanitizeValue(obj.stack) } : {})
    }
  }

  // Handle arrays
  if (Array.isArray(obj)) {
    return obj.map(item => sanitizeForLogging(item, maxDepth - 1))
  }

  // Handle objects
  const sanitized: Record<string, unknown> = {}

  for (const [key, value] of Object.entries(obj as Record<string, unknown>)) {
    const lowerKey = key.toLowerCase().replace(/[_-]/g, '')

    // Check if key is sensitive
    const isSensitiveKey = SENSITIVE_KEYS.some(sensitiveKey =>
      lowerKey.includes(sensitiveKey.toLowerCase().replace(/[_-]/g, ''))
    )

    // Check if key might contain genetic data
    const isGeneticKey =
      lowerKey.includes('gene') ||
      lowerKey.includes('variant') ||
      lowerKey.includes('mutation') ||
      lowerKey.includes('hgvs') ||
      lowerKey.includes('genomic')

    if (isSensitiveKey) {
      sanitized[key] = '[REDACTED_SENSITIVE]'
    } else if (isGeneticKey && typeof value === 'string') {
      // Special handling for genetic data
      sanitized[key] = sanitizeGeneticValue(value)
    } else if (typeof value === 'object' && value !== null) {
      // Recursively sanitize nested objects
      sanitized[key] = sanitizeForLogging(value, maxDepth - 1)
    } else {
      // Sanitize primitive values
      sanitized[key] = sanitizeValue(value as string | number | boolean)
    }
  }

  return sanitized
}

/**
 * Sanitizes primitive values by checking against sensitive patterns
 *
 * @param value - The value to sanitize
 * @returns Sanitized value
 */
function sanitizeValue(value: string | number | boolean | unknown): unknown {
  if (typeof value !== 'string') {
    return value
  }

  let sanitized = value

  // Apply regex patterns to detect and redact sensitive values
  SENSITIVE_VALUE_PATTERNS.forEach(pattern => {
    const matches = sanitized.match(pattern)
    if (matches) {
      matches.forEach(match => {
        // Determine redaction type based on pattern
        if (match.includes('@')) {
          sanitized = sanitized.replace(match, '[REDACTED_EMAIL]')
        } else if (match.startsWith('chr')) {
          sanitized = sanitized.replace(match, '[REDACTED_COORDINATE]')
        } else if (match.startsWith('c.') || match.startsWith('p.')) {
          sanitized = sanitized.replace(match, '[REDACTED_VARIANT]')
        } else if (match.match(/^\d{3}-?\d{2}-?\d{4}$/)) {
          sanitized = sanitized.replace(match, '[REDACTED_SSN]')
        } else if (match.startsWith('eyJ') || match.split('.').length === 3) {
          sanitized = sanitized.replace(match, '[REDACTED_TOKEN]')
        } else {
          sanitized = sanitized.replace(match, '[REDACTED]')
        }
      })
    }
  })

  return sanitized
}

/**
 * Special sanitization for genetic values
 *
 * @param value - The genetic value to sanitize
 * @returns Sanitized genetic value
 */
function sanitizeGeneticValue(value: string): string {
  // Check if value contains known sensitive gene names with variants
  for (const gene of GENETIC_PATTERNS.sensitiveGenes) {
    if (
      value.includes(gene) &&
      (value.includes(':') || value.includes('c.') || value.includes('p.'))
    ) {
      return `[REDACTED_${gene}_VARIANT]`
    }
  }

  // Check for genetic identifiers
  if (GENETIC_PATTERNS.isGeneticIdentifier(value)) {
    return '[REDACTED_GENETIC_ID]'
  }

  // Default sanitization
  return sanitizeValue(value) as string
}

/** Result of log entry sanitization */
export interface SanitizedLogEntry {
  message: string
  data: unknown
}

const SENSITIVE_URL_PARAMS = [
  'token',
  'key',
  'secret',
  'password',
  'passwd',
  'pwd',
  'jwt',
  'auth',
  'bearer',
  'credential'
]

/**
 * Redact sensitive query parameters (e.g. password-reset tokens, API keys) from a URL.
 */
export function sanitizeUrl(raw: string): string {
  if (!raw) return raw
  try {
    const isAbsolute = /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw)
    const parsed = new URL(raw, 'http://localhost')
    let changed = false

    if (parsed.password) {
      parsed.password = 'REDACTED'
      changed = true
    }

    for (const key of new Set(parsed.searchParams.keys())) {
      const norm = key.toLowerCase().replace(/[_-]/g, '')
      if (SENSITIVE_URL_PARAMS.some(param => norm.includes(param))) {
        parsed.searchParams.set(key, 'REDACTED')
        changed = true
      }
    }

    if (!changed) return raw
    return isAbsolute ? parsed.toString() : `${parsed.pathname}${parsed.search}${parsed.hash}`
  } catch {
    const q = raw.indexOf('?')
    return q === -1 ? raw : `${raw.slice(0, q)}?[REDACTED]`
  }
}

/**
 * Sanitizes log entry message and data
 *
 * @param message - Log message
 * @param data - Optional data object
 * @returns Sanitized message and data
 */
export function sanitizeLogEntry(
  message: string,
  data: unknown = null
): Pick<LogEntry, 'message'> & { data: unknown } {
  return {
    message: sanitizeValue(message || '') as string,
    data: data ? sanitizeForLogging(data) : null
  }
}
