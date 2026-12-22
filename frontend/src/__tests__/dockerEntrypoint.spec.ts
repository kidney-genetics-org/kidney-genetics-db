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

function start() {
  const script = readFileSync(resolve(import.meta.dirname, '../../docker-entrypoint.sh'), 'utf-8')
    .replaceAll('/usr/share/nginx/html', `${root}/html`)
    .replaceAll('/etc/nginx/conf.d', root)
  execFileSync('sh', ['-c', script], { env: { ...process.env, API_BASE_URL: 'https://api.test' } })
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

  it('writes the configured URLs', () => {
    const window: { _env_?: Record<string, string> } = {}
    new Function('window', read('env-config.js'))(window)
    expect(window._env_).toMatchObject({ API_BASE_URL: 'https://api.test', WS_URL: '/ws' })
  })
})
