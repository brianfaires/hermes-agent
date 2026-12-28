import { chmodSync, existsSync, mkdirSync, mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { expect, it } from 'vitest'

import { removeHome } from './perf/lib/remove-home.mjs'

it.skipIf(process.platform === 'win32')('removes a home holding a locked Python environment', () => {
  const home = mkdtempSync(join(tmpdir(), 'perf-remove-'))
  const generation = join(home, 'installs', 'aaaa', 'environments', 'gen')
  const site = join(generation, 'venv', 'lib')
  mkdirSync(site, { recursive: true })
  writeFileSync(join(generation, '.lease-managed'), '')
  writeFileSync(join(site, 'pkg.py'), '')
  for (const folder of [site, join(generation, 'venv')]) chmodSync(folder, 0o555)

  removeHome(home)
  expect(existsSync(home)).toBe(false)
})
