// app-builder-lib 27.0.0-alpha.6 runs on tar 8 (scoped override in pnpm-workspace.yaml). Its two tar
// callsites are exercised through the real modules: dist/targets/archive.js `tar()` (create, then
// 7za compresses; a recording stub stands in for 7za) and dist/util/electronGet.js `extractArchive()`
// (extract with strip: 1 into a locked temp dir, then an atomic move).
import { chmodSync, existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, readlinkSync, realpathSync, statSync, symlinkSync, truncateSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { beforeAll, expect, test } from 'vitest'

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const appBuilderDir = realpathSync(join(repo, 'apps/desktop/node_modules/app-builder-lib'))
const tar = createRequire(join(appBuilderDir, 'package.json'))('tar')
const load = rel => import(pathToFileURL(join(appBuilderDir, rel)).href)

let work, archiveTar, extractArchive

// A small app tree with what a Linux bundle holds: an executable, a data file and a library symlink.
function appTree(root) {
  mkdirSync(join(root, 'resources'), { recursive: true })
  writeFileSync(join(root, 'hermes'), '#!/bin/sh\necho hermes\n')
  chmodSync(join(root, 'hermes'), 0o755)
  writeFileSync(join(root, 'resources/app.asar'), Buffer.alloc(70_000, 7))
  writeFileSync(join(root, 'libffmpeg.so.1'), 'lib')
  symlinkSync('libffmpeg.so.1', join(root, 'libffmpeg.so'))
}

async function listEntries(file) {
  const entries = {}
  await tar.list({ file, onEntry: e => { entries[e.path] = { type: e.type, mode: e.mode, linkpath: e.linkpath, uid: e.uid } } })
  return entries
}

beforeAll(async () => {
  work = mkdtempSync(join(tmpdir(), 'app-builder-tar8-'))
  const stub = join(work, '7za-stub')
  writeFileSync(stub, '#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/7za-args"\n')
  ;({ tar: archiveTar } = await load('dist/targets/archive.js'))
  ;({ extractArchive } = await load('dist/util/electronGet.js'))
  ;(await load('dist/toolsets/7zip.js')).setSevenZipPath(stub)
})

test('the desktop build resolves app-builder-lib onto tar 8', () => {
  expect(Number(createRequire(join(appBuilderDir, 'package.json'))('tar/package.json').version.split('.')[0])).toBeGreaterThanOrEqual(8)
})

test.each([
  ['a Linux tar.gz target', false, 'Hermes-1.0.0'],
  ['a macOS app bundle', true, 'Hermes.app'],
])('archive.js tar() packs %s with the expected top directory', async (_name, isMacApp, top) => {
  const dir = mkdtempSync(join(work, 'pack-'))
  const dirToArchive = isMacApp ? join(dir, 'Hermes.app') : join(dir, 'linux-unpacked')
  appTree(dirToArchive)
  const tarFile = join(dir, 'out.tar')
  const outFile = join(dir, 'Hermes-1.0.0.tar.gz')
  await archiveTar({
    compression: 'normal', format: 'tar.gz', outFile, dirToArchive, isMacApp,
    tempDirManager: { getTempFile: async () => tarFile },
  })

  const entries = await listEntries(tarFile)
  const at = name => entries[`${top}/${name}`]
  expect(at('hermes')).toMatchObject({ type: 'File', mode: 0o755 })
  expect(at('resources/app.asar')).toMatchObject({ type: 'File' })
  expect(at('libffmpeg.so')).toMatchObject({ type: 'SymbolicLink', linkpath: 'libffmpeg.so.1' })
  // portable: no owner data in the archive
  expect(Object.values(entries).every(e => e.uid === undefined)).toBe(true)
  expect(Object.keys(entries).every(p => p === `${top}/` || p.startsWith(`${top}/`))).toBe(true)
  // the finished tar goes on to 7za with the output path
  expect(readFileSync(join(work, '7za-args'), 'utf8').trim().split('\n').slice(-2)).toEqual([outFile, tarFile])

  const out = mkdtempSync(join(work, 'unpack-'))
  await tar.extract({ file: tarFile, cwd: out })
  expect(readFileSync(join(out, top, 'resources/app.asar'))).toEqual(readFileSync(join(dirToArchive, 'resources/app.asar')))
  expect(statSync(join(out, top, 'hermes')).mode & 0o777).toBe(0o755)
  expect(readlinkSync(join(out, top, 'libffmpeg.so'))).toBe('libffmpeg.so.1')
})

async function tgz(name, entries) {
  const file = join(work, name)
  await tar.create({ gzip: true, file, portable: true, preservePaths: true }, entries)
  return file
}

test('electronGet extractArchive() strips the top directory and keeps modes and links', async () => {
  const src = mkdtempSync(join(work, 'toolset-'))
  appTree(join(src, '7zip-linux-x64'))
  const file = join(work, '7zip-linux-x64.tar.gz')
  await tar.create({ gzip: true, file, cwd: src, portable: true }, ['7zip-linux-x64'])

  const dest = join(work, 'extracted-toolset')
  await extractArchive(file, dest)
  expect(statSync(join(dest, 'hermes')).mode & 0o777).toBe(0o755)
  expect(readFileSync(join(dest, 'resources/app.asar')).length).toBe(70_000)
  expect(lstatSync(join(dest, 'libffmpeg.so')).isSymbolicLink()).toBe(true)
  expect(existsSync(`${dest}.tmp`)).toBe(false)
})

test('extractArchive() rejects a truncated archive and leaves no destination', async () => {
  const src = mkdtempSync(join(work, 'truncated-'))
  appTree(join(src, 'top'))
  const file = join(work, 'truncated.tar.gz')
  await tar.create({ gzip: true, file, cwd: src, portable: true }, ['top'])
  truncateSync(file, Math.floor(statSync(file).size / 2))

  const dest = join(work, 'truncated-dest')
  await expect(extractArchive(file, dest)).rejects.toThrow()
  expect(existsSync(dest)).toBe(false)
})

test('extractArchive() keeps entries that climb out of the destination out of it', async () => {
  const file = await tgz('escape.tar.gz', [
    new tar.WriteEntry({ path: 'top/inside.txt' }, 'ok'),
    new tar.WriteEntry({ path: 'top/../../escaped.txt' }, 'bad'),
    new tar.WriteEntry({ path: '/abs-escaped.txt' }, 'bad'),
  ])
  expect(Object.keys(await listEntries(file))).toContain('top/../../escaped.txt')
  const dest = join(work, 'escape-dest')
  await extractArchive(file, dest)
  expect(readFileSync(join(dest, 'inside.txt'), 'utf8')).toBe('ok')
  expect(existsSync(join(work, 'escaped.txt'))).toBe(false)
  expect(existsSync(join(dirname(work), 'escaped.txt'))).toBe(false)
  expect(existsSync('/abs-escaped.txt')).toBe(false)
})
