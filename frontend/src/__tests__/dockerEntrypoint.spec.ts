// @vitest-environment node
/** Runs the container's entrypoint script on a copy of the paths it writes to */
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { execFileSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const PAGE =
  '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">' +
  '<script type="module" async src="/assets/app.js"></script></head><body><header></header></body></html>'
const TAG = '<script src="/env-config.js"></script>'
const pages = ['index.html', 'about/index.html', 'app-shell/index.html']

let root: string
const read = (path: string) => readFileSync(join(root, 'html', path), 'utf-8')

function start(env: Record<string, string> = {}) {
  const script = readFileSync(resolve(import.meta.dirname, '../../docker-entrypoint.sh'), 'utf-8')
    .replaceAll('/usr/share/nginx/html', `${root}/html`)
    .replaceAll('/etc/nginx/conf.d', root)
  execFileSync('sh', ['-c', script], {
    env: { ...process.env, API_BASE_URL: 'https://api.test', ...env }
  })
}

beforeAll(() => {
  root = mkdtempSync(join(tmpdir(), 'kgdb-entrypoint-'))
  for (const page of pages) {
    mkdirSync(join(root, 'html', page, '..'), { recursive: true })
    writeFileSync(join(root, 'html', page), PAGE)
  }
  start()
  start() // a restarted container keeps its files
})

afterAll(() => rmSync(root, { recursive: true, force: true }))

describe('docker-entrypoint.sh', () => {
  it.each(pages)('loads the runtime config once and before the async app module in %s', page => {
    expect(read(page)).toBe(PAGE.replace('<head>', `<head>${TAG}`))
  })

  function runtimeConfig() {
    const window: { _env_?: Record<string, string> } = {}
    new Function('window', read('env-config.js'))(window)
    return window._env_
  }

  it('writes the configured URLs', () => {
    expect(runtimeConfig()).toMatchObject({ API_BASE_URL: 'https://api.test', WS_URL: '/ws' })
  })

  it('keeps the config readable when a value has special characters', () => {
    const value = String.raw`https://x.test/"\n\${'$'}HOME$(id)&'</script>`
    start({ MCP_BASE_URL: value })
    expect(runtimeConfig()).toMatchObject({ MCP_BASE_URL: value, API_BASE_URL: 'https://api.test' })
    expect(read('env-config.js')).not.toContain('</script>')
  })
})
