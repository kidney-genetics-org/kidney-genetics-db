/**
 * Post-build script: generates meta-only HTML shells for gene detail pages.
 * Each shell has correct <title>, <meta>, and JSON-LD baked into the SPA shell.
 * The Vue SPA still hydrates/mounts normally on the client.
 *
 * Usage: tsx scripts/generate-gene-pages.ts
 * Requires: API running at localhost:8000 (or VITE_API_URL env var)
 */

import { readFileSync, writeFileSync, mkdirSync } from 'fs'
import { join } from 'path'
import { pathToFileURL } from 'url'

const DIST_DIR = join(import.meta.dirname, '..', 'dist')
const API_URL = process.env.VITE_API_URL || 'http://localhost:8000'
const SITE_URL = process.env.VITE_SITE_URL || 'https://kidney-genetics.org'

interface GeneAttributes {
  approved_symbol: string
  approved_name?: string | null
  hgnc_id?: string | null
  ensembl_gene_id?: string | null
  ncbi_gene_id?: string | null
  evidence_score?: number | null
}

type GeneResource = { id: string; type: string; attributes: GeneAttributes }

interface ApiResponse {
  data: GeneResource[]
  meta?: { page_count?: number }
}

// The gene list endpoint rejects page[size] above 100 (backend get_jsonapi_params)
const PAGE_SIZE = 100
const FIELDS = 'approved_symbol,approved_name,hgnc_id,ensembl_gene_id,ncbi_gene_id,evidence_score'

/** Fetch every gene, one page at a time, until meta.page_count is exhausted */
export async function fetchAllGenes(fetchFn: typeof fetch = fetch): Promise<GeneResource[]> {
  const genes: GeneResource[] = []
  for (let page = 1; ; page++) {
    const url = `${API_URL}/api/genes?fields=${FIELDS}&page[number]=${page}&page[size]=${PAGE_SIZE}`
    let response = await fetchFn(url)
    // More pages than the API allows per minute
    for (let attempt = 0; response.status === 429 && attempt < 3; attempt++) {
      const seconds = Number(response.headers.get('Retry-After')) || 60
      console.log(`Rate limited at page ${page}, waiting ${seconds} s...`)
      await new Promise(resolve => setTimeout(resolve, seconds * 1000))
      response = await fetchFn(url)
    }
    if (!response.ok) {
      throw new Error(`API returned ${response.status}: ${await response.text()}`)
    }
    const body = (await response.json()) as ApiResponse
    const pageCount = body.meta?.page_count
    if (typeof pageCount !== 'number') {
      throw new Error('API response is missing meta.page_count; cannot page through genes')
    }
    genes.push(...body.data)
    if (page >= pageCount || body.data.length === 0) return genes
  }
}

function escapeHtml(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function escapeAttr(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

function serializeJsonLd(data: unknown): string {
  return JSON.stringify(data)
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029')
}

export function isSafeGeneSymbol(symbol: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(symbol) && !symbol.includes('..')
}

export function renderGenePageHtml(
  template: string,
  attrs: GeneAttributes,
  siteUrl = SITE_URL
): string {
  const symbol = attrs.approved_symbol
  const name = attrs.approved_name || ''
  const score = attrs.evidence_score != null ? attrs.evidence_score.toFixed(1) : ''

  const title = name
    ? `${symbol} (${name}) — Kidney Disease Gene Evidence | KGDB`
    : `${symbol} — Kidney Disease Gene Evidence | KGDB`

  const description = `${symbol} kidney disease gene detail.${score ? ` Evidence score: ${score}.` : ''} Disease associations, expression data, and annotations from multiple genomic sources.`

  const url = `${siteUrl}/genes/${encodeURIComponent(symbol)}`
  const safeUrl = escapeAttr(url)

  const sameAs: string[] = []
  if (attrs.hgnc_id)
    sameAs.push(`https://www.genenames.org/data/gene-symbol-report/#!/hgnc_id/${attrs.hgnc_id}`)
  if (attrs.ncbi_gene_id) sameAs.push(`https://www.ncbi.nlm.nih.gov/gene/${attrs.ncbi_gene_id}`)
  if (attrs.ensembl_gene_id)
    sameAs.push(`https://www.ensembl.org/Homo_sapiens/Gene/Summary?g=${attrs.ensembl_gene_id}`)

  const jsonLd = serializeJsonLd({
    '@context': 'https://schema.org',
    '@type': 'Gene',
    'dct:conformsTo': 'https://bioschemas.org/profiles/Gene/1.0-RELEASE',
    name: symbol,
    ...(name ? { description: name } : {}),
    identifier: attrs.hgnc_id ?? symbol,
    url,
    sameAs,
    taxonomicRange: {
      '@type': 'Taxon',
      name: 'Homo sapiens',
      '@id': 'https://identifiers.org/taxonomy:9606'
    }
  })

  return template
    .replace(/<title>[^<]*<\/title>/, () => `<title>${escapeHtml(title)}</title>`)
    .replace(
      '</head>',
      () =>
        `  <meta name="description" content="${escapeAttr(description)}">\n` +
        `  <meta property="og:title" content="${escapeAttr(title)}">\n` +
        `  <meta property="og:description" content="${escapeAttr(description)}">\n` +
        `  <meta property="og:url" content="${safeUrl}">\n` +
        `  <link rel="canonical" href="${safeUrl}">\n` +
        `  <script type="application/ld+json">${jsonLd}</` +
        `script>\n` +
        `</head>`
    )
}

async function main() {
  const template = readFileSync(join(DIST_DIR, 'app-shell', 'index.html'), 'utf-8')

  console.log(`Fetching genes from ${API_URL}/api/genes ...`)
  const genes = await fetchAllGenes()
  console.log(`Got ${genes.length} genes`)

  let generated = 0

  for (const gene of genes) {
    const attrs = gene.attributes
    const symbol = attrs.approved_symbol
    if (!isSafeGeneSymbol(symbol)) {
      console.warn(`Skipping unsafe gene symbol: ${JSON.stringify(symbol)}`)
      continue
    }

    const html = renderGenePageHtml(template, attrs)
    const outDir = join(DIST_DIR, 'genes', symbol)
    mkdirSync(outDir, { recursive: true })
    writeFileSync(join(outDir, 'index.html'), html)
    generated++
  }

  console.log(`Generated ${generated} gene page HTML shells`)
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((err: unknown) => {
    console.error('Gene page generation failed:', err)
    process.exit(1)
  })
}
