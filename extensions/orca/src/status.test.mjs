import assert from 'node:assert/strict'
import test from 'node:test'
import { summarize } from './status.mjs'

const live = { kind: 'orca-bot', state: 'running', activity: 'done', type: 'available', generation: 1,
  heartbeat_ns: '1800000000000000001', has_error: false, needs_review: 0 }
const stopped = { ...live, state: 'stopped' }
const project = { repo: 'owner/one', name: '甲', waiting: [], events: [], partial: false }
const batch = (a, b) => ({
  rows: { first: { name: '设计', ...a }, second: { name: '编排', ...b } },
  projects: [project]
})
const healthy = batch(live, live)
const now = new Date(2026, 11, 28, 10).getTime()
const sample = (a, b) => summarize(batch(a, b), null, now).item

test('message counts and handoff stay in role details, separate from waiting tickets', () => {
  const role = { ...live, taken_at: now / 1000 - 3000, type: 'unavailable', queued: 1, claimed: 2, needs_review: 3 }
  const { item, snapshot } = summarize(batch(live, role), null, now)
  assert.equal(item.text, 'Kitchen')
  assert.equal(item.tone, 'warning')
  assert.equal(snapshot.rows[1].state, '待命')
  assert.equal(snapshot.rows[1].detail, '12/28 09:10 接岗 · 排队 1 · 已领取 2 · 待核对 3 · Orca 不可用')
  assert.equal(snapshot.rows[0].detail, '')
  assert.equal(snapshot.summary, '2 个待命 · 3 条待核对')
  assert.doesNotMatch(item.tooltip, /\n|等你回应/)
  assert.equal(sample(live, { ...live, needs_review: 1 }).tone, 'warning')
  assert.equal(sample(live, { ...live, type: 'unavailable' }).tone, 'warning')
  assert.equal(sample(live, { ...live, queued: 1, claimed: 1 }).tone, 'success')
})

test('verified work and requests for input survive a stopped watch and reset its timer', () => {
  const gap = summarize(batch(stopped, live), null, now)
  for (const activity of ['working', 'waiting', 'blocked']) {
    const working = activity === 'working'
    const current = batch({ ...stopped, activity }, live)
    let result = gap
    for (const delta of [15000, 60000, 120000]) {
      result = summarize(current, result, now + delta)
      const row = result.snapshot.rows[0]
      assert.equal(row.state, working ? '工作中' : '等待回应')
      assert.equal(row.tone, working ? 'working' : 'waiting')
      assert.equal(row.detail, '')
      assert.equal(result.snapshot.summary, '1 个' + row.state + ' · 1 个待命')
      assert.equal(result.item.tone, working ? 'success' : 'warning')
      assert.equal(result.stopped.size, 0)
    }
    const done = summarize(batch(stopped, live), result, now + 135000)
    assert.equal(done.snapshot.rows[0].detail, '')
    assert.equal(done.stopped.get('first').since, now + 135000)
  }
})

test('unverified activity cannot imply idle, work, or an overdue restart', () => {
  for (const activity of [undefined, null, 'unknown', ['working', 'done']]) {
    const roles = batch({ ...live, activity, queued: 2 }, { ...stopped, activity, claimed: 1 })
    const first = summarize(roles, null, now)
    const result = summarize(roles, first, now + 90000)
    assert.equal(result.item.tone, 'warning')
    assert.equal(result.snapshot.summary, '2 个状态待确认')
    assert.deepEqual(result.states, ['running', 'stopped'])
    assert.deepEqual(result.snapshot.rows.map(row => row.detail), ['排队 2', '已领取 1'])
    assert.equal(result.stopped.size, 0)
  }
  for (const state of ['starting', 'stopping']) {
    const result = summarize(batch({ ...live, state }, live), null, now)
    assert.equal(result.item.tone, 'warning')
    assert.equal(result.snapshot.rows[0].state, '状态待确认')
  }
})

test('only continuous done observations with identical generation and heartbeat flag delayed recovery', () => {
  const both = batch(stopped, stopped)
  let prev = summarize(both, null, now)
  for (const delta of [15000, 30000, 45000, 60000]) {
    assert.equal(prev.item.tone, 'warning')
    assert.equal(prev.snapshot.rows[0].state, '状态待确认')
    assert.equal(prev.snapshot.rows[0].detail, '')
    prev = summarize(both, prev, now + delta)
  }
  assert.equal(prev.item.tone, 'warning')
  assert.equal(prev.snapshot.rows[0].state, '状态待确认')
  assert.equal(prev.snapshot.rows[0].detail, '收信未恢复')
  for (const change of [{ generation: 2 }, { heartbeat_ns: '1800000000000000002' }]) {
    const changed = batch(stopped, { ...stopped, ...change })
    const result = summarize(changed, prev, now + 75000)
    assert.deepEqual(result.snapshot.rows.map(row => row.detail), ['收信未恢复', ''])
  }
  const resumed = summarize(healthy, prev, now + 75000)
  assert.equal(resumed.item.tone, 'success')
  assert.equal(resumed.stopped.size, 0)
  const missed = summarize({}, prev, now + 75000)
  assert.equal(summarize(both, missed, now + 90000).snapshot.rows[0].detail, '')
})

test('explicit watch faults stay visible independently of active work', () => {
  for (const [fault, note] of [[{ state: 'stale' }, '心跳过期'], [{ state: 'error' }, '收信出错'],
    [{ ...stopped, has_error: true }, '收信出错']]) {
    for (const activity of ['working', 'blocked']) {
      const roles = batch({ ...live, ...fault, activity }, { ...live, ...fault })
      const { item, snapshot } = summarize(roles, null, now)
      assert.equal(item.tone, 'warning')
      assert.equal(snapshot.rows[0].state, activity === 'working' ? '工作中' : '等待回应')
      assert.equal(snapshot.rows[1].state, '异常')
      assert.deepEqual(snapshot.rows.map(row => row.detail), [note, note])
    }
    assert.equal(sample({ ...live, ...fault }, { ...live, ...fault }).tone, 'danger')
    const active = sample({ ...live, ...fault, activity: 'working' }, live)
    assert.equal(active.tone, 'warning')
    assert.ok(active.tooltip.includes(note))
  }
  for (const type of ['unavailable', undefined]) {
    const role = { ...stopped, activity: 'working', type }
    const { item, snapshot } = summarize(batch(role, live), null, now)
    assert.equal(item.tone, 'warning')
    assert.match(snapshot.rows[0].detail, /Orca/)
    assert.equal(snapshot.rows[0].state, '工作中')
  }
})

test('missing or invalid data for one role preserves its peer and the raw invalid marker', () => {
  for (const invalid of [null, {}, { ...live, kind: 'native' }, { ...live, generation: null },
    { ...live, state: 'invalid' }, { ...live, heartbeat_ns: '', activity: 'working' }]) {
    const { item, states } = summarize(batch(live, invalid), null, now)
    assert.equal(item.tone, 'warning')
    assert.equal(item.tooltip, '1 个待命 · 1 个状态待确认')
    assert.deepEqual(states, ['running', 'unknown'])
  }
  assert.equal(sample(null, null).tone, 'warning')
})

test('discovery changes the denominator and removes stop history independently of display names', () => {
  const a = { ...stopped, name: '总设计' }
  const b = { ...live, name: '总设计', heartbeat_age: 4 }
  const first = summarize({ rows: { a, b, c: live, d: live }, projects: [project] }, null, now)
  assert.equal(first.snapshot.summary, '3 个待命 · 1 个状态待确认')
  assert.equal(first.snapshot.rows[1].heartbeat, now / 1000 - 4)
  assert.equal(first.snapshot.rows.length, 4)
  const next = summarize({ rows: { b }, projects: [project] }, first, now + 15000)
  assert.equal(next.snapshot.summary, '1 个待命')
  assert.equal(next.stopped.size, 0)
  const empty = summarize({ rows: {} }, next, now + 30000)
  assert.equal(empty.item.tone, 'neutral')
  assert.equal(empty.item.text, 'Kitchen')
  assert.equal(empty.snapshot.error, '未发现已绑定的岗位')
  assert.equal(empty.snapshot.rows.length, 0)
  const lost = summarize({ error: '连接已断开' }, first, now + 35000)
  assert.equal(lost.item.tone, 'neutral')
  assert.equal(lost.snapshot.rows.length, 0)
  assert.match(lost.snapshot.error, new RegExp(first.snapshot.stamp))
})

const view = (...projects) => summarize({ ...healthy, projects }, null, now)
const other = { ...project, repo: 'owner/two', name: '乙' }
const waiting = [{ number: 1, title: '示例' }]
const event = (number, kind, at) => ({ number, kind, at, role: '' })

test('the freshest verified queue wins across hosts even when empty, while activity merges by ticket', () => {
  const old = { ...project, waiting, waitingAt: 100.1, events: [event(1, 'claimed', 80), event(2, 'done', 70)] }
  const fresh = { ...project, repo: 'Owner/ONE', waiting: [], waitingAt: 100.9, events: [event(1, 'closed', 100)] }
  for (const sources of [[old, fresh], [fresh, old]]) {
    const { snapshot, item } = view(...sources)
    assert.equal(item.tone, 'success')
    assert.equal(snapshot.projects.length, 1)
    assert.deepEqual(snapshot.projects[0].waiting, [])
    assert.deepEqual(snapshot.activities.map(e => e.kind), ['closed', 'done'])
  }
  assert.deepEqual(view(old, { ...fresh, waiting: null }).snapshot.projects[0].waiting, waiting)
})

test('only a verified empty list clears the warning, independent of activity coverage', () => {
  const clear = view({ ...project, events: null })
  assert.equal(clear.item.tone, 'success')
  assert.equal(clear.snapshot.activityPartial, true)
  assert.deepEqual(clear.snapshot.projects[0].waiting, [])
  assert.doesNotMatch(clear.item.tooltip, /回应|工单/)
  for (const unknown of [view(), view({ ...project, waiting: null }), view(project, { ...other, waiting: null })]) {
    assert.equal(unknown.item.tone, 'warning')
    assert.match(unknown.item.tooltip, /待回应工单/)
    assert.doesNotMatch(unknown.item.tooltip, /0 张/)
    assert.equal(unknown.snapshot.error, undefined)
  }
  const partial = view({ ...project, waiting }, { ...other, waiting: null })
  assert.match(partial.item.tooltip, /已知 1 张等你回应 · 已查 1\/2 个项目/)
  assert.equal(partial.snapshot.projects[1].waiting, null)
  assert.equal(partial.snapshot.activityPartial, false)
})

test('waiting and latest changes use case-insensitive repositories and distinct issue numbers', () => {
  const one = { ...project, waiting: [...waiting, ...waiting], events: [
    event(1, 'closed', 90), event(2, 'claimed', 70), event(3, 'blocked', 75)
  ] }
  const two = { ...other, waiting, events: [
    { ...event(1, 'pass', 95), role: '核查' }, event(2, 'changes', 80), event(2, 'done', 78)
  ], partial: true }
  const duplicate = { ...project, repo: 'Owner/ONE', waiting, events: [event(1, 'reopened', 100)] }
  const { item, snapshot } = view(one, two, duplicate)
  assert.equal(item.tone, 'warning')
  assert.match(item.tooltip, /2 张等你回应/)
  assert.deepEqual(snapshot.projects.map(p => p.waiting), [waiting, waiting])
  assert.deepEqual(snapshot.activities, [
    { repo: project.repo, project: project.name, ...event(1, 'reopened', 100) },
    { repo: other.repo, project: other.name, ...event(1, 'pass', 95), role: '核查' },
    { repo: other.repo, project: other.name, ...event(2, 'changes', 80) }
  ])
  assert.equal(snapshot.activityPartial, true)
  assert.deepEqual(view(one, two, duplicate).snapshot, snapshot)
})

test('only plain bounded display fields and valid links reach the panel', () => {
  const title = '  A\n B\t' + '🌱'.repeat(100)
  const valid = { ...project, name: ' 甲\n 乙 ', waiting: [{ number: 1, title, body: 'hidden' }],
    events: [{ ...event(5, 'done', 42), role: '开发\n 甲', id: 'hidden' }, event(5, 'other', 43),
      event(6, 'pass', -1), event(7, 'done', now), event(8.5, 'closed', 45)] }
  const { snapshot } = view(valid)
  assert.deepEqual(snapshot.projects[0].waiting, [{ number: 1, title: 'A B ' + '🌱'.repeat(76) }])
  assert.deepEqual(snapshot.activities, [
    { repo: project.repo, project: '甲 乙', ...event(5, 'done', 42), role: '开发 甲' }
  ])
  assert.equal(snapshot.activityPartial, true)
  for (const repo of ['a/b/c', 'a/..', 'a/evil?', 'https://bad', null, 'x/y\n']) {
    const invalid = view({ ...valid, repo }).snapshot
    assert.equal(invalid.projects[0].waiting, null)
    assert.deepEqual(invalid.activities, [])
  }
  for (const number of [0, -1, '1', Number.MAX_SAFE_INTEGER + 1]) {
    assert.equal(view({ ...project, waiting: [{ number }] }).snapshot.projects[0].waiting, null)
  }
})

test('display titles remove only redundant labels and preserve task identifiers and full hover text', () => {
  for (const [title, shortTitle] of [
    ['[甲] #42 3B step-40 · 120 题评测（已同步评测记录）', '3B step-40 · 120 题评测'],
    ['owner/one: [EXP-7] 1B 三轮复测', '[EXP-7] 1B 三轮复测'],
    ['ONE：重跑全部对照实验（1B step-30）', '重跑全部对照实验（1B step-30）'],
    ['[EXP-7] 训练与验证（第二阶段）', '[EXP-7] 训练与验证（第二阶段）'],
    ['#42：复查说明', '复查说明'],
    ['#420 检查输入', '#420 检查输入'],
    ['[EXP-7] 作业复查（运行 2）', '[EXP-7] 作业复查（运行 2）'],
    ['[甲]', '[甲]'],
    ['甲方要求复核', '甲方要求复核']
  ]) {
    const { snapshot } = view({ ...project, events: [{ ...event(42, 'done', 10), title }] })
    assert.equal(snapshot.activities[0].title, title)
    assert.equal(snapshot.activities[0].shortTitle, shortTitle)
  }
})

test('event titles are single-line, bounded and optional without changing action or rank', () => {
  const title = '  A\n\u202eB\0' + '🌱'.repeat(300)
  const events = [
    { ...event(1, 'done', 100), title: '旧标题' }, { ...event(1, 'closed', 105), title: '  ' },
    { ...event(2, 'pass', 103), title }, { ...event(3, 'claimed', 104), title: {} }
  ]
  const { snapshot } = view({ ...project, events })
  const [first, second, third] = snapshot.activities
  assert.deepEqual(snapshot.activities.map(row => row.kind), ['closed', 'claimed', 'pass'])
  for (const row of [first, second]) {
    assert.ok(!('title' in row))
    assert.ok(!('shortTitle' in row))
  }
  assert.equal(third.title, 'A B ' + '🌱'.repeat(252))
  assert.equal(third.shortTitle, third.title)
  assert.equal(snapshot.activityPartial, false)
})
