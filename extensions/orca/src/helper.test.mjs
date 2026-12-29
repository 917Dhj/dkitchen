import assert from 'node:assert/strict'
import { mkdtemp, readFile, readdir, rm, stat, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { prepareHelper } from './helper.mjs'

async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'kitchen test-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const source = join(root, 'Peek.swift')
  const cache = join(root, 'cache')
  await writeFile(source, 'v1')
  const calls = []
  const run = async (path, args, options) => {
    calls.push(path)
    if (path === '/usr/bin/xcode-select') return
    assert.equal(path, '/usr/bin/xcrun')
    assert.deepEqual(args.slice(0, 4), ['swiftc', '-O', '-swift-version', '6'])
    assert.equal(args[5], '-o')
    assert.ok(options.timeout > 10000)
    await writeFile(args[6], await readFile(args[4]), { mode: 0o755 })
  }
  const build = (extra = {}) => prepareHelper({ source, cache, run, log() {}, onBuild() {}, ...extra })
  return { source, root, cache, calls, build }
}

test('a clean checkout builds outside the plugin and reuses the executable until Swift changes', async t => {
  const { source, root, cache, calls, build } = await fixture(t)
  const first = await build()
  assert.ok(first.startsWith(cache + '/'))
  assert.ok((await stat(first)).mode & 0o100)
  assert.equal(await readFile(first, 'utf8'), 'v1')
  assert.equal(await build(), first)
  assert.deepEqual(calls, ['/usr/bin/xcode-select', '/usr/bin/xcrun'])
  await writeFile(source, 'v2')
  const second = await build()
  assert.notEqual(second, first)
  assert.equal(await readFile(second, 'utf8'), 'v2')
  assert.deepEqual((await readdir(root)).sort(), ['Peek.swift', 'cache'])
  await rm(second)
  assert.equal(await build(), second)
  assert.equal(calls.length, 6)
  assert.equal(await build({ rebuild: true }), second)
  assert.equal(calls.length, 8)
})

test('missing tools give an actionable message without trying to install them', async t => {
  const { build } = await fixture(t)
  const calls = []
  await assert.rejects(build({ run: async path => { calls.push(path); throw new Error('unavailable') } }),
    /xcode-select --install/)
  assert.deepEqual(calls, ['/usr/bin/xcode-select'])
})

test('a failed compile never publishes a partial executable and can be retried', async t => {
  const { build, cache } = await fixture(t)
  await assert.rejects(build({ run: async (path, args) => {
    if (path !== '/usr/bin/xcrun') return
    await writeFile(args.at(-1), 'partial', { mode: 0o755 })
    throw new Error('compile failed')
  } }))
  assert.deepEqual((await readdir(cache, { recursive: true, withFileTypes: true })).filter(e => e.isFile()), [])
  assert.equal(await readFile(await build(), 'utf8'), 'v1')
})

test('a cancelled compiler cannot publish even if it completed before the abort was handled', async t => {
  const { build, cache, calls } = await fixture(t)
  const controller = new AbortController()
  await assert.rejects(build({ signal: controller.signal, run: async (path, args, { signal }) => {
    assert.equal(signal, controller.signal)
    if (path !== '/usr/bin/xcrun') return
    await writeFile(args.at(-1), 'late', { mode: 0o755 })
    controller.abort()
  } }), { name: 'AbortError' })
  assert.deepEqual((await readdir(cache, { recursive: true, withFileTypes: true })).filter(e => e.isFile()), [])
  await build()
  assert.equal(calls.length, 2)
})
