// @vitest-environment node
import { describe, it, expect } from 'vitest'
import { checkHead } from '../../scripts/check-prerender.mjs'

const options = { route: '/genes', templateTitle: 'Default', siteUrl: 'https://x.org' }
const page = (head: string) => `<html><head>${head}</head><body></body></html>`
const GOOD = [
  '<title>Genes</title>',
  '<link rel="canonical" href="https://x.org/genes">',
  '<meta property="og:url" content="https://x.org/genes">',
  '<script type="application/ld+json">{"@type":"WebSite"}</script>'
]

describe('check:prerender', () => {
  it('accepts a page with its own head', () => {
    expect(checkHead(page(GOOD.join('')), options)).toEqual([])
  })

  it('reports everything missing when the head was never rendered', () => {
    const template =
      '<title>Default</title><meta property="og:url" content="https://x.org/"><meta name="a">'
    expect(checkHead(page(template), options)).toEqual([
      '<title> is still the index.html default: "Default"',
      'expected 1 canonical link, found 0',
      'og:url is "https://x.org/", expected "https://x.org/genes"',
      'no JSON-LD'
    ])
  })

  it('reports duplicates and broken JSON-LD', () => {
    const problems = checkHead(
      page([...GOOD, GOOD[1], '<script type="application/ld+json">{oops</script>'].join('')),
      options
    )
    expect(problems[0]).toBe('expected 1 canonical link, found 2')
    expect(problems[1]).toMatch(/^JSON-LD does not parse/)
  })
})
