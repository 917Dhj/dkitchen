import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { readFileSync } from 'node:fs'
import { PassThrough } from 'node:stream'
import test from 'node:test'
import { popover, start } from './worker.mjs'

const live = { kind: 'orca-bot', state: 'running', activity: 'done', type: 'available', generation: 1,
  heartbeat_ns: '1800000000000000001', has_error: false }
const project = { repo: 'owner/one', name: '甲', waiting: [], events: [], partial: false }
const frame = (a, b, projects = [project]) => JSON.stringify({ rows: { 甲: a, 乙: b }, projects, elapsed_ms: 400 }) + '\n'
const healthy = frame(live, live)

function setup(t, sources = [{ host: 'example' }], available = () => true) {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: Date.now() })
  const children = [], items = [], snapshots = [], logs = []
  const orca = { log(line) { logs.push(line) } }
  const stop = start(orca, sources, source => {
    if (!available(source)) return null
    const child = Object.assign(new EventEmitter(), {
      stdin: new PassThrough(), stdout: new PassThrough(), stderr: new PassThrough(),
      kill() { this.killed = true }
    })
    children.push(child)
    return child
  }, (snapshot, item) => { snapshots.push(snapshot); items.push(item) })
  t.after(stop)
  return { children, items, snapshots, logs, stop, tick: ms => t.mock.timers.tick(ms) }
}

test('the status item keeps the same command and has no extra privileges', () => {
  const manifest = JSON.parse(readFileSync(new URL('../orca-plugin.json', import.meta.url), 'utf8'))
  assert.deepEqual(manifest.capabilities, [])
  assert.deepEqual(manifest.contributes.commands.map(command => command.id), ['overview'])
  const [item] = manifest.contributes.statusBarItems
  assert.equal(item.id, 'watch')
  assert.equal(item.icon, 'bot')
  assert.equal(item.command, 'overview')
  assert.equal(item.text, 'Kitchen')
  assert.doesNotMatch(JSON.stringify(manifest), /监听/)
})

test('one SSH process streams multiple frames, including a split UTF-8 character', async t => {
  const { children, items, snapshots, tick } = setup(t)
  const { stdin, stdout } = children[0]
  assert.equal(stdin.read(), null)
  let acknowledgements = ''
  stdin.on('data', chunk => { acknowledgements += chunk })
  const data = Buffer.from(healthy)
  const at = data.indexOf('甲') + 1
  stdout.write(data.subarray(0, at))
  assert.equal(items.at(-1).tone, 'neutral')
  assert.equal(snapshots.at(-1).error, '正在连接')
  stdout.write(data.subarray(at))
  assert.equal(items.at(-1).tone, 'success')
  for (let i = 0; i < 5; i++) {
    tick(15000)
    stdout.write(frame(live, null))
    assert.equal(items.at(-1).text, 'Kitchen')
    assert.equal(items.at(-1).tooltip, '1 个待命 · 1 个状态待确认')
  }
  assert.equal(children.length, 1)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(acknowledgements, 'ok\n'.repeat(6))
})

test('a silent stream expires at 35 seconds and late data cannot restore green', t => {
  const { children, items, tick } = setup(t)
  const first = children[0]
  first.stdout.write(healthy)
  tick(34999)
  assert.equal(items.at(-1).tone, 'success')
  tick(1)
  assert.ok(first.killed)
  assert.match(items.at(-1).tooltip, /35 秒未收到有效状态/)
  assert.doesNotMatch(items.at(-1).tooltip, /暂无/)
  first.stdout.write(healthy)
  assert.equal(items.at(-1).tone, 'neutral')
  tick(2000)
  children[1].stdout.write(healthy)
  assert.equal(items.at(-1).tone, 'success')
})

test('invalid role batches revoke green immediately and do not reset the watchdog', t => {
  const { children, items, tick } = setup(t)
  const child = children[0]
  child.stdout.write(healthy)
  tick(15000)
  child.stdout.write(frame(null, null, []))
  assert.equal(items.at(-1).tone, 'neutral')
  tick(20000)
  assert.ok(child.killed)
})

test('disconnect retries once with bounded backoff, then resets after recovery', t => {
  const { children, items, tick, stop } = setup(t)
  children[0].stdout.write(healthy)
  for (const wait of [2, 4, 8, 16, 32, 60, 60]) {
    const n = children.length
    children.at(-1).emit('error', new Error())
    children.at(-1).emit('close', 1)
    assert.equal(items.at(-1).tone, 'neutral')
    tick(wait * 1000 - 1)
    assert.equal(children.length, n)
    tick(1)
    assert.equal(children.length, n + 1)
  }
  children.at(-1).stdout.write(healthy)
  assert.equal(items.at(-1).tone, 'success')
  children.at(-1).emit('close', 1)
  assert.match(items.at(-1).tooltip, /2 秒后重连/)
  const n = children.length
  stop()
  tick(60000)
  assert.equal(children.length, n)
})

test('unload closes the active stream and ignores close callbacks', t => {
  const { children, items, tick, stop } = setup(t)
  stop()
  assert.ok(children[0].killed)
  children[0].emit('close', 0)
  tick(60000)
  assert.equal(children.length, 1)
  assert.equal(items.length, 1)
})

test('no bindings keeps discovery alive and later bindings appear on the same stream', t => {
  const { children, items, snapshots, tick } = setup(t)
  for (let i = 0; i < 4; i++) {
    tick(15000)
    children[0].stdout.write('{"rows":{},"projects":[],"elapsed_ms":20}\n')
    assert.equal(items.at(-1).text, 'Kitchen')
    assert.equal(snapshots.at(-1).error, '未发现已绑定的岗位')
  }
  children[0].stdout.write(healthy)
  assert.equal(items.at(-1).text, 'Kitchen')
  assert.equal(snapshots.at(-1).error, undefined)
  assert.equal(children.length, 1)
})

const both = [{ local: true }, { host: 'example' }]
const localFrame = frame({ ...live, activity: 'working', heartbeat_age: 4 }, undefined,
  [{ ...project, waiting: [{ number: 1, title: 'Local' }], waitingAt: 100 }])

test('local discovery needs no host and picks up the first installation without restarting', t => {
  let installed = false
  const { children, snapshots, tick, stop } = setup(t, [{ local: true }], () => installed)
  assert.equal(children.length, 0)
  assert.equal(snapshots.at(-1).error, '未发现已绑定的岗位')
  installed = true
  tick(15000)
  children[0].stdout.write(localFrame)
  assert.equal(snapshots.at(-1).rows[0].state, '工作中')
  assert.doesNotMatch(snapshots.at(-1).rows[0].detail, /本机|远程/)
  stop()
  assert.ok(children[0].killed)
})

test('local and remote streams isolate role IDs, heartbeat times, failures and cleanup', t => {
  const { children, snapshots, items, tick, stop } = setup(t, both)
  const [local, remote] = children
  local.stdout.write(localFrame)
  const heartbeat = snapshots.at(-1).rows[0].heartbeat
  tick(8000)
  remote.stdout.write(healthy)
  const mixed = snapshots.at(-1)
  assert.equal(mixed.rows.length, 3)
  assert.equal(mixed.rows[0].heartbeat, heartbeat)
  assert.match(mixed.rows[0].detail, /本机/)
  assert.match(mixed.rows[1].detail, /远程/)
  assert.equal(mixed.projects.length, 1)
  assert.equal(mixed.projects[0].waiting.length, 1)
  remote.emit('close', 1)
  assert.equal(snapshots.at(-1).rows.length, 1)
  assert.equal(snapshots.at(-1).error, undefined)
  assert.match(snapshots.at(-1).notice, /远程/)
  assert.match(items.at(-1).tooltip, /已知 1 张/)
  tick(2000)
  children[2].stdout.write(healthy)
  assert.equal(snapshots.at(-1).notice, undefined)
  assert.equal(snapshots.at(-1).rows.length, 3)
  local.stdout.write('bad data\n')
  assert.match(snapshots.at(-1).notice, /本机/)
  assert.equal(snapshots.at(-1).rows.length, 2)
  assert.equal(snapshots.at(-1).projects[0].waiting.length, 0)
  assert.equal(items.at(-1).tone, 'warning')
  stop()
  tick(60000)
  assert.equal(children.length, 3)
  assert.ok(children.every(child => child.killed))
})

test('a healthy sibling cannot keep an unresponsive process alive', t => {
  const { children, snapshots, tick } = setup(t, both)
  children[0].stdout.write(localFrame)
  for (let i = 0; i < 2; i++) {
    tick(15000)
    children[1].stdout.write(healthy)
  }
  tick(5000)
  assert.ok(children[0].killed)
  assert.ok(!children[1].killed)
  assert.equal(snapshots.at(-1).rows.length, 2)
  assert.match(snapshots.at(-1).notice, /本机.*35 秒/)
})

test('bad SSH configuration keeps the local Kitchen visible', t => {
  const { children, snapshots } = setup(t, [{ local: true }, { error: '配置错误' }])
  assert.equal(children.length, 1)
  children[0].stdout.write(localFrame)
  assert.equal(snapshots.at(-1).error, undefined)
  assert.match(snapshots.at(-1).notice, /配置错误/)
  assert.equal(snapshots.at(-1).rows[0].state, '工作中')
})

test('large multi-repository samples fit, and no ticket data reaches logs or survives a disconnect', t => {
  const { children, items, snapshots, logs, tick } = setup(t)
  const [child] = children
  const waiting = Array.from({ length: 100 }, (_, i) => ({ number: 36001 + i, title: '🌱'.repeat(80) }))
  const events = [{ kind: 'claimed', number: 36002, role: 'hidden-role', title: '[甲] hidden-title', at: 4000 }]
  const projects = Array.from({ length: 4 }, (_, i) => ({ ...project, repo: 'team/repo' + i, waiting, events }))
  const data = Buffer.from(frame(live, live, projects))
  const split = data.indexOf('🌱') + 2
  child.stdout.write(data.subarray(0, split))
  child.stdout.write(data.subarray(split))
  assert.equal(items.at(-1).tone, 'warning')
  assert.match(items.at(-1).tooltip, /400 张等你回应/)
  assert.equal(snapshots.at(-1).projects[0].waiting[0].title, waiting[0].title)
  assert.equal(snapshots.at(-1).activities.length, 3)
  assert.equal(snapshots.at(-1).activities[0].title, '[甲] hidden-title')
  assert.equal(snapshots.at(-1).activities[0].shortTitle, 'hidden-title')
  assert.doesNotMatch(JSON.stringify([logs, items]), /🌱|team|36002|hidden-role|hidden-title/)
  assert.doesNotMatch(logs.join(' '), /400(?!ms)|等你回应/)
  child.emit('close', 1)
  assert.deepEqual(snapshots.at(-1).projects, [])
  assert.deepEqual(snapshots.at(-1).activities, [])
  assert.match(snapshots.at(-1).error, /连接已断开/)
  tick(2000)
  children[1].stdout.write(healthy)
  assert.equal(items.at(-1).tone, 'success')
  assert.equal(snapshots.at(-1).error, undefined)
  assert.deepEqual(snapshots.at(-1).activities, [])
})

test('ticket coverage does not reset a failed role watchdog', t => {
  const { children, snapshots, tick } = setup(t)
  const [child] = children
  tick(15000)
  child.stdout.write(frame(null, null, [{ ...project, waiting: [{ number: 1, title: '' }] }]))
  assert.equal(snapshots.at(-1).error, undefined)
  assert.equal(snapshots.at(-1).projects[0].waiting.length, 1)
  tick(20000)
  assert.ok(child.killed)
  assert.deepEqual(snapshots.at(-1).projects, [])
})

test('a malformed or oversized frame disconnects without leaking its contents', t => {
  const { children, snapshots, logs, tick } = setup(t)
  for (const data of ['private\n', '{"rows":[],"elapsed_ms":0}\n', 'private' + '界'.repeat(400000)]) {
    const child = children.at(-1)
    child.stdout.write(healthy)
    child.stdout.write(data)
    assert.ok(child.killed)
    assert.match(snapshots.at(-1).error, /远端返回/)
    assert.doesNotMatch(logs.join(' '), /private/)
    tick(2000)
  }
})

const settle = () => new Promise(resolve => setImmediate(resolve))

function panel(t, prepare = async () => '/cache/KitchenPeek') {
  let click
  const children = [], items = [], logs = []
  const orca = {
    commands: { register(id, fn) { assert.equal(id, 'overview'); click = fn } },
    host: { call(method, item) { items.push({ method, ...item }) } },
    log(line) { logs.push(line) }
  }
  const peek = popover(orca, executable => {
    assert.equal(executable, '/cache/KitchenPeek')
    const child = Object.assign(new EventEmitter(), { stdin: new PassThrough(), stdout: new PassThrough() })
    children.push(child)
    return child
  }, prepare)
  const send = snapshot => peek.update(snapshot, { text: 'Kitchen', tone: 'success', tooltip: '2 个待命' })
  const read = () => JSON.parse(children.at(-1).stdin.read())
  t.after(peek.close)
  return { click, send, read, children, items, logs, close: peek.close }
}

test('only the command opens the popover, using the latest snapshot without another query', async t => {
  const { click, send, read, children, items, close } = panel(t)
  const snapshot = { rows: [{ name: '设计' }] }
  send(snapshot)
  await settle()
  assert.equal(items.at(-1).method, 'statusBar.update')
  assert.deepEqual(read(), { show: false, ...snapshot })
  click()
  assert.deepEqual(read(), { show: true, ...snapshot })
  send({ rows: [] })
  assert.deepEqual(read(), { show: false, rows: [] })
  click()
  assert.deepEqual(read(), { show: true, rows: [] })
  assert.equal(children.length, 1)
  close()
  assert.equal(children[0].stdin.writableEnded, true)
})

test('a slow build coalesces clicks and delivers only the latest snapshot when ready', async t => {
  let finish, builds = 0
  const { click, send, read, children, items } = panel(t, ({ onBuild }) => {
    builds++
    onBuild()
    return new Promise(resolve => { finish = resolve })
  })
  send({ stamp: 'first' })
  click()
  click()
  send({ stamp: 'latest' })
  assert.equal(builds, 1)
  assert.equal(children.length, 0)
  assert.match(items.at(-1).text, /构建/)
  finish('/cache/KitchenPeek')
  await settle()
  assert.deepEqual(read(), { show: true, stamp: 'latest' })
  assert.equal(items.at(-1).text, 'Kitchen')
  assert.equal(items.at(-1).tone, 'success')
})

test('build failures persist across refreshes and retry only on click', async t => {
  let builds = 0
  const { click, send, read, items, logs } = panel(t, async () => {
    if (++builds === 1) throw new Error('private/compiler/path')
    return '/cache/KitchenPeek'
  })
  send({ stamp: 'first' })
  await settle()
  send({ stamp: 'new' })
  assert.equal(builds, 1)
  assert.equal(items.at(-1).tone, 'warning')
  assert.match(items.at(-1).tooltip, /点击重试/)
  assert.doesNotMatch(JSON.stringify([items, logs]), /private/)
  click()
  await settle()
  assert.deepEqual(read(), { show: true, stamp: 'new' })
  assert.equal(items.at(-1).tooltip, '2 个待命')
})

test('unloading aborts compilation and a late result cannot launch the helper', async t => {
  let finish, signal
  const { click, close, children } = panel(t, options => {
    signal = options.signal
    return new Promise(resolve => { finish = resolve })
  })
  click()
  close()
  assert.ok(signal.aborted)
  finish('/cache/KitchenPeek')
  await settle()
  assert.equal(children.length, 0)
})

test('a bad cached process prompts a rebuild on the next click, not on polls', async t => {
  const rebuilds = []
  const { click, send, children, items, read } = panel(t, async ({ rebuild }) => {
    rebuilds.push(rebuild)
    return '/cache/KitchenPeek'
  })
  send({ stamp: 'first' })
  await settle()
  children[0].emit('close', 1)
  send({ stamp: 'latest' })
  assert.equal(items.at(-1).tone, 'warning')
  assert.deepEqual(rebuilds, [false])
  click()
  await settle()
  assert.deepEqual(rebuilds, [false, true])
  assert.deepEqual(read(), { show: true, stamp: 'latest' })
})

test('valid watch reports keep the stream alive even when work signals are unavailable', t => {
  const { children, items, snapshots, tick } = setup(t)
  const [child] = children
  const stopped = { ...live, state: 'stopped', activity: undefined }
  for (let i = 0; i < 6; i++) {
    tick(15000)
    child.stdout.write(frame(stopped, stopped))
    assert.equal(snapshots.at(-1).summary, '2 个状态待确认')
    assert.equal(items.at(-1).tone, 'warning')
  }
  assert.equal(children.length, 1)
  assert.ok(!child.killed)
})
