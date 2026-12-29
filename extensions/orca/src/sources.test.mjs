import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { localPython, readSources } from './sources.mjs'

function fixture(t) {
  const home = realpathSync(mkdtempSync(join(tmpdir(), 'kitchen-sources-')))
  t.after(() => rmSync(home, { recursive: true, force: true }))
  return home
}

test('SSH is opt-in and a malformed alias never disables local discovery', t => {
  const home = fixture(t)
  const dir = join(home, '.config/dkitchen-orca')
  const file = join(dir, 'config.json')
  const local = { local: true }
  assert.deepEqual(readSources(home), [local])
  mkdirSync(dir, { recursive: true })
  writeFileSync(file, JSON.stringify({ host: 'kitchen-test' }))
  assert.deepEqual(readSources(home), [local, { host: 'kitchen-test' }])
  for (const data of ['{', 'null', '{}', '{"host":"-oProxyCommand=bad"}', '{"host":"a b"}']) {
    writeFileSync(file, data)
    const [first, second] = readSources(home)
    assert.deepEqual(first, local)
    assert.equal(second.host, undefined)
    assert.match(second.error, /config.json/)
  }
})

test('pipx keeps the virtual environment interpreter even when Python is a symlink', t => {
  const home = fixture(t)
  const bin = join(home, 'pipx/venvs/dkitchen/bin')
  mkdirSync(bin, { recursive: true })
  mkdirSync(join(home, '.local/bin'), { recursive: true })
  const python = join(bin, 'python3')
  symlinkSync(process.execPath, python)
  writeFileSync(join(bin, 'ding'), '#!' + python + '\nfrom dkitchen.ding import main\n')
  symlinkSync(join(bin, 'ding'), join(home, '.local/bin/ding'))
  assert.equal(localPython(home, ''), python)
})

test('PATH, user pip and wrapped venv scripts resolve without running ding', t => {
  const home = fixture(t)
  const bin = join(home, 'a directory/bin')
  const user = join(home, 'Library/Python/3.12/bin')
  for (const dir of [bin, user]) mkdirSync(dir, { recursive: true })
  const python = join(bin, 'python')
  writeFileSync(python, '')
  writeFileSync(join(bin, 'ding'), '#!/bin/sh\nfrom dkitchen.ding import main\n')
  assert.equal(localPython(home, bin), python)
  const userPython = join(user, 'python3.12')
  writeFileSync(userPython, '')
  writeFileSync(join(user, 'ding'), '#!' + userPython + '\nfrom dkitchen.ding import main\n')
  writeFileSync(join(bin, 'ding'), '#!/bin/sh\nexit 1\n')
  assert.equal(localPython(home, bin), userPython)
})
