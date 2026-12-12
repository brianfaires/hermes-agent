// node-gyp 12.4.0 runs on tar 8 only through patches/node-gyp@12.4.0.patch: tar 8's extract() is a
// promise over a file, not a writable pipeline destination, so the patched install downloads the
// headers tarball to a private temp file, checks it against SHASUMS256.txt, then extracts. These
// tests drive the real `node-gyp install` that @electron/rebuild resolves, against a local server.
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { gzipSync } from 'node:zlib'
import { afterAll, beforeAll, beforeEach, expect, test } from 'vitest'

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const rebuildDir = realpathSync(join(repo, 'apps/desktop/node_modules/@electron/rebuild'))
const nodeGypDir = dirname(createRequire(join(rebuildDir, 'package.json')).resolve('node-gyp/package.json'))
const gypRequire = createRequire(join(nodeGypDir, 'package.json'))
const tar = gypRequire('tar')
const createGyp = gypRequire('node-gyp')

const VERSION = '26.0.0'
const TARBALL = `node-v${VERSION}-headers.tar.gz`
const sha256 = buf => createHash('sha256').update(buf).digest('hex')
const shasums = (name, buf) => `${sha256(buf)}  ${name}\n${'0'.repeat(64)}  node-v${VERSION}.tar.gz\n`

let work, server, base, routes, archive, savedTmp

// A real headers tarball: two files node-gyp keeps (.h, .gypi) and one it filters out.
function buildArchive(dir) {
  const root = join(dir, `node-v${VERSION}`)
  mkdirSync(join(root, 'include/node'), { recursive: true })
  writeFileSync(join(root, 'include/node/node.h'), '#define NODE_TEST_HEADER 1\n'.repeat(400))
  writeFileSync(join(root, 'common.gypi'), "{ 'variables': {} }\n")
  writeFileSync(join(root, 'README.md'), 'not a header\n')
  const file = join(dir, TARBALL)
  tar.createSync({ gzip: true, file, cwd: dir, portable: true }, [`node-v${VERSION}`])
  return readFileSync(file)
}

const serve = body => (_req, res) => res.writeHead(200, { 'content-length': body.length }).end(body)
const status = code => (_req, res) => res.writeHead(code).end()

function setRoutes(tarballHandler, sums) {
  routes = {
    [`/v${VERSION}/${TARBALL}`]: tarballHandler,
    [`/v${VERSION}/SHASUMS256.txt`]: typeof sums === 'function' ? sums : serve(Buffer.from(sums)),
  }
}

async function install(distUrl = base, extra = []) {
  const gyp = createGyp()
  gyp.parseArgv(['node', 'node-gyp', 'install', `--dist-url=${distUrl}`, '--loglevel=silent', ...extra, VERSION])
  gyp.devDir = join(work, 'devdir')
  await gyp.commands.install([VERSION])
  return join(gyp.devDir, VERSION)
}

const leftovers = () => readdirSync(process.env.TMPDIR).filter(n => /^node-gyp-(tmp|dl)-/.test(n))

async function expectRejectedClean(pattern) {
  await expect(install()).rejects.toThrow(pattern)
  expect(existsSync(join(work, 'devdir', VERSION, 'installVersion'))).toBe(false)
  expect(leftovers()).toEqual([])
}

beforeAll(async () => {
  work = mkdtempSync(join(tmpdir(), 'node-gyp-tar8-'))
  mkdirSync(join(work, 'tmp'))
  // os.tmpdir() reads TMPDIR on each call; a private one lets the tests see node-gyp's temp dirs.
  savedTmp = process.env.TMPDIR
  process.env.TMPDIR = join(work, 'tmp')
  archive = buildArchive(work)
  server = createServer((req, res) => (routes[req.url] ?? status(404))(req, res))
  // A sandboxed run that permits a single loopback port passes it in; otherwise any free port.
  await new Promise(done => server.listen(Number(process.env.TAR8_TEST_PORT) || 0, '127.0.0.1', done))
  base = `http://127.0.0.1:${server.address().port}`
})

afterAll(async () => {
  process.env.TMPDIR = savedTmp
  await new Promise(done => server.close(done))
})

beforeEach(() => {
  rmSync(join(work, 'devdir'), { recursive: true, force: true })
  setRoutes(serve(archive), shasums(TARBALL, archive))
})

test('the desktop build resolves node-gyp onto tar 8', () => {
  expect(Number(gypRequire('tar/package.json').version.split('.')[0])).toBeGreaterThanOrEqual(8)
})

test('a verified headers download extracts only the header files', async () => {
  const devDir = await install()
  expect(readFileSync(join(devDir, 'include/node/node.h'), 'utf8')).toContain('NODE_TEST_HEADER')
  expect(existsSync(join(devDir, 'common.gypi'))).toBe(true)
  expect(existsSync(join(devDir, 'README.md'))).toBe(false)
  expect(readFileSync(join(devDir, 'installVersion'), 'utf8').trim()).toMatch(/^\d+$/)
  expect(leftovers()).toEqual([])
})

// tar stops reading at the end-of-archive blocks; the checksum must still cover every byte served.
const trailingAfterGzip = () => Buffer.concat([archive, Buffer.from('trailing bytes after the gzip member')])
const trailingInsideGzip = () => {
  const inner = Buffer.concat([...tar.createSync({ cwd: work, portable: true }, [`node-v${VERSION}`])])
  return gzipSync(Buffer.concat([inner, Buffer.alloc(4096, 0x41)]))
}

test.each([
  ['after the gzip stream', trailingAfterGzip],
  ['inside the gzip stream after the tar end blocks', trailingInsideGzip],
])('the checksum covers trailing bytes %s', async (_where, makeBody) => {
  const body = makeBody()
  setRoutes(serve(body), shasums(TARBALL, body.subarray(0, body.length - 16)))
  await expectRejectedClean(/local checksum [0-9a-f]{64} not match remote/)
})

test('trailing bytes inside the gzip stream extract once the full body matches', async () => {
  const body = trailingInsideGzip()
  setRoutes(serve(body), shasums(TARBALL, body))
  const devDir = await install()
  expect(existsSync(join(devDir, 'include/node/node.h'))).toBe(true)
})

test('trailing bytes after the gzip stream still fail extraction when the full body matches', async () => {
  const body = trailingAfterGzip()
  setRoutes(serve(body), shasums(TARBALL, body))
  await expectRejectedClean(/./)
})

test('a checksum mismatch rejects before anything is extracted', async () => {
  setRoutes(serve(archive), shasums(TARBALL, Buffer.from('other bytes')))
  await expectRejectedClean(/not match remote/)
  expect(existsSync(join(work, 'devdir', VERSION))).toBe(false)
})

test('a SHASUMS256.txt without the tarball rejects', async () => {
  setRoutes(serve(archive), `${'1'.repeat(64)}  node-v${VERSION}.tar.gz\n`)
  await expectRejectedClean(/not match remote undefined/)
})

test.each([
  ['a truncated archive', () => archive.subarray(0, Math.floor(archive.length / 2))],
  ['a corrupt gzip stream', () => Buffer.concat([archive.subarray(0, 64), Buffer.alloc(256, 0xff), archive.subarray(320)])],
  ['a body that is not gzip at all', () => Buffer.from('<html>captive portal</html>')],
])('%s that matches its checksum still rejects', async (_name, makeBody) => {
  const body = makeBody()
  setRoutes(serve(body), shasums(TARBALL, body))
  await expectRejectedClean(/./)
})

test('a connection closed before the declared length rejects', async () => {
  setRoutes((_req, res) => {
    res.writeHead(200, { 'content-length': archive.length })
    res.write(archive.subarray(0, 100), () => res.socket.end())
  }, shasums(TARBALL, archive))
  await expectRejectedClean(/./)
})

test('a socket reset mid-body rejects', async () => {
  setRoutes((_req, res) => {
    res.writeHead(200, { 'content-length': archive.length })
    res.write(archive.subarray(0, 100), () => res.socket.resetAndDestroy())
  }, shasums(TARBALL, archive))
  await expectRejectedClean(/./)
})

// 404 rather than 5xx: node-gyp's undici RetryAgent retries a 5xx before failing.
test('non-200 responses reject', async () => {
  setRoutes(status(404), shasums(TARBALL, archive))
  await expectRejectedClean(/404 response downloading/)

  setRoutes(serve(archive), status(404))
  await expectRejectedClean(/404\s+status code downloading checksum/)
})

// The RetryAgent retries the failed lookup with backoff, so this takes a few seconds.
test('an unresolvable host maps to the network-connectivity error', async () => {
  await expect(install('http://node-gyp-tar8-test.invalid')).rejects.toThrow(/network connectivity/)
  expect(leftovers()).toEqual([])
}, 20_000)

// node-gyp has no cancellation API: a cancelled native build is a killed node-gyp process. A kill
// mid-download must leave no usable-looking install, and the next `install --ensure` recovers.
test('a process killed mid-download leaves no install and the next --ensure run recovers', async () => {
  let started
  const stalled = new Promise(done => { started = done })
  setRoutes((_req, res) => {
    res.writeHead(200, { 'content-length': archive.length })
    res.write(archive.subarray(0, 100), started)
  }, shasums(TARBALL, archive))

  const script = `
    const gyp = require(${JSON.stringify(join(nodeGypDir, 'lib/node-gyp.js'))})()
    gyp.parseArgv(['node', 'node-gyp', 'install', '--dist-url=${base}', '--loglevel=silent', '${VERSION}'])
    gyp.devDir = ${JSON.stringify(join(work, 'devdir'))}
    gyp.commands.install(['${VERSION}'])`
  const child = spawn(process.execPath, ['-e', script], { stdio: 'ignore', env: process.env })
  const exited = new Promise(done => child.on('exit', (code, signal) => done({ code, signal })))
  await stalled
  child.kill('SIGTERM')
  expect(await exited).toEqual({ code: null, signal: 'SIGTERM' })
  expect(existsSync(join(work, 'devdir', VERSION, 'installVersion'))).toBe(false)

  setRoutes(serve(archive), shasums(TARBALL, archive))
  const devDir = await install(base, ['--ensure'])
  expect(existsSync(join(devDir, 'include/node/node.h'))).toBe(true)
})
