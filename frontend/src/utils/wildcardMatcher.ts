/**
 * Wildcard Pattern Matcher
 *
 * Utility for matching strings against wildcard patterns.
 * Supports:
 * - * (asterisk): matches zero or more characters
 * - ? (question mark): matches exactly one character
 *
 * Examples:
 * - "COL*" matches "COL4A1", "COLQ", "COL1A1"
 * - "PKD?" matches "PKD1", "PKD2" but not "PKD10"
 * - "*A1" matches "COL4A1", "NPHS1"
 *
 * @module utils/wildcardMatcher
 */

/** Result of a wildcard pattern validation */
export interface PatternValidationResult {
  isValid: boolean
  error: string | null
}

/**
 * Test if a value matches a wildcard pattern in O(n * m) worst-case time
 * without dynamic regex compilation (immune to ReDoS).
 *
 * @param value - Value to test (e.g., "COL4A1")
 * @param pattern - Wildcard pattern (e.g., "COL*")
 * @returns True if value matches pattern
 */
export function matchesWildcard(value: string, pattern: string): boolean {
  if (!value || !pattern) {
    return false
  }

  const s = value.toLowerCase()
  const p = pattern.toLowerCase()
  let si = 0
  let pi = 0
  let starIdx = -1
  let matchIdx = 0

  while (si < s.length) {
    if (pi < p.length && (p[pi] === '?' || p[pi] === s[si])) {
      si++
      pi++
    } else if (pi < p.length && p[pi] === '*') {
      starIdx = pi
      matchIdx = si
      pi++
    } else if (starIdx !== -1) {
      pi = starIdx + 1
      matchIdx++
      si = matchIdx
    } else {
      return false
    }
  }

  while (pi < p.length && p[pi] === '*') {
    pi++
  }

  return pi === p.length
}

/**
 * Validate wildcard pattern syntax
 *
 * @param pattern - Pattern to validate
 * @returns Validation result with isValid and error properties
 *
 * @example
 * validatePattern("COL*")     // { isValid: true, error: null }
 * validatePattern("")         // { isValid: false, error: "Pattern cannot be empty" }
 */
export function validatePattern(pattern: string): PatternValidationResult {
  if (!pattern || pattern.trim() === '') {
    return {
      isValid: false,
      error: 'Pattern cannot be empty'
    }
  }

  // Check for potential performance issues with patterns like "***"
  if (/\*{3,}/.test(pattern)) {
    return {
      isValid: false,
      error: 'Too many consecutive wildcards (*)'
    }
  }

  return {
    isValid: true,
    error: null
  }
}
