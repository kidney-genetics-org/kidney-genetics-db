/**
 * Post-build check: prerendered public pages must carry their own head tags.
 *
 * Crawlers and link previews read dist/ without running JS. When the app and vite-ssg resolve
 * different unhead versions, the head is silently dropped and every page ships the template's
 * generic title, no canonical and no JSON-LD.
 *
 * Usage: npm run build && npm run check:prerender
 */

import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { JSDOM } from 'jsdom'

const FRONTEND_DIR = join(dirname(fileURLToPath(import.meta.url)), '..')
const SITE_URL = process.env.VITE_SITE_URL || 'https://kidney-genetics.org'

export const CHECKED_ROUTES = ['/', '/genes', '/about', '/curation/associations']

/** Problems with one page's head; an empty list means the page is fine */
export function checkHead(html, { route, templateTitle, siteUrl = SITE_URL }) {
  const { document } = new JSDOM(html).window
  const problems = []
  const expectedUrl = `${siteUrl}${route}`

  const expectOne = (label, values) => {
    if (values.length !== 1) problems.push(`expected 1 ${label}, found ${values.length}`)
    else if (values[0] !== expectedUrl) {
      problems.push(`${label} is "${values[0]}", expected "${expectedUrl}"`)
    }
  }

  const titles = [...document.head.querySelectorAll('title')].map(el => el.textContent.trim())
  if (titles.length !== 1) problems.push(`expected 1 <title>, found ${titles.length}`)
  else if (!titles[0] || titles[0] === templateTitle) {
    problems.push(`<title> is still the index.html default: "${titles[0]}"`)
  }

  expectOne(
    'canonical link',
    [...document.head.querySelectorAll('link[rel="canonical"]')].map(el => el.getAttribute('href'))
  )
  expectOne(
    'og:url',
    [...document.head.querySelectorAll('meta[property="og:url"]')].map(el =>
      el.getAttribute('content')
    )
  )

  const jsonLd = [...document.querySelectorAll('script[type="application/ld+json"]')]
  if (jsonLd.length === 0) problems.push('no JSON-LD')
  for (const script of jsonLd) {
    try {
      JSON.parse(script.textContent)
    } catch (error) {
      problems.push(`JSON-LD does not parse: ${error.message}`)
    }
  }
  return problems
}

function main() {
  const template = readFileSync(join(FRONTEND_DIR, 'index.html'), 'utf-8')
  const templateTitle = new JSDOM(template).window.document.title.trim()
  let failed = 0

  for (const route of CHECKED_ROUTES) {
    let problems
    try {
      const html = readFileSync(join(FRONTEND_DIR, 'dist', route, 'index.html'), 'utf-8')
      problems = checkHead(html, { route, templateTitle })
    } catch (error) {
      problems = [`cannot read the prerendered page (run "npm run build" first): ${error.message}`]
    }
    if (problems.length) failed++
    console.log(`${problems.length ? 'FAIL' : 'ok  '} ${route}`)
    for (const problem of problems) console.log(`       - ${problem}`)
  }

  if (failed) {
    console.error(`\n${failed} of ${CHECKED_ROUTES.length} prerendered pages have a wrong head.`)
    process.exit(1)
  }
}

if (process.argv[1] === fileURLToPath(import.meta.url)) main()
