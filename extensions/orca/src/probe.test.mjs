import assert from 'node:assert/strict'
import { execFileSync, spawn, spawnSync } from 'node:child_process'
import { once } from 'node:events'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import test from 'node:test'

// Resolve Python before restricting PATH to isolate the probe from the real Orca CLI.
const python = process.env.PYTHON || execFileSync('python3', ['-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim()
const probe = readFileSync(new URL('./probe.py', import.meta.url), 'utf8')
  .replace('INTERVAL = 15', 'INTERVAL = 0.05')

// Local workers supply the Orca CLI path. Remote probes add it themselves.
const env = home => ({ HOME: home, PATH: process.platform === 'darwin' ? join(home, '.orca/cli/bin') : '/nonexistent' })

const fake = `
import json, shutil, sys
from pathlib import Path
from types import SimpleNamespace

orca = roles = ding = github = inbox = config = watch = sys.modules[__name__]
def local_host():
    return "here"
def registry(repo):
    return Path.home() / (repo + ".jsonl")
def events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]
def _latest(path):
    return list({(row["repo"], row["role"]): row for row in events(path)}.values())
def read_cache_with_timestamp(key, *, ttl):
    assert ttl == 300
    cache = Path.home() / "cache.json"
    page = json.loads(cache.read_text()).get(key) if cache.exists() else None
    if page:
        return SimpleNamespace(**page), 123.5 if "labels=waiting" in key else 123
def bot_binding(row):
    return SimpleNamespace(**row) if row["kind"] == "orca-bot" else None
def _metadata(*args, runtime_id=None, timeout=None):
    with (Path.home() / "calls").open("a") as log:
        print(*args, file=log)
    if not shutil.which("orca"):
        raise ValueError("private metadata error")
    assert shutil.which("orca") == str(Path.home() / ".orca/cli/bin/orca")
    if args == ("status",):
        return {}, "changed" if (Path.home() / "switched").exists() else "private-runtime"
    if runtime_id not in (None, "private-runtime"):
        raise ValueError("runtime changed")
    if args[:3] == ("bot", "chats", "--bot"):
        assert runtime_id == "private-runtime"
        if (Path.home() / "failed").exists() and args[3] == "private-设计甲":
            raise ValueError("private chat unavailable")
        return {}, runtime_id
    if args == ("agent", "list"):
        assert runtime_id == "private-runtime"
        path = Path.home() / "agents.json"
        if not path.exists():
            raise ValueError("private unavailable")
        return json.loads(path.read_text()), runtime_id
    assert args == ("bot", "list")
    return {"bots": [dict(id="private-" + n, name=n) for n in ("设计甲", "设计乙", "新岗", "异常", "未绑定", "厨房设计")]}, "private-runtime"
def bot_status(binding, repo, role, generation):
    assert binding.host == local_host()
    assert (repo, role, generation) == (binding.repo, binding.role, binding.generation)
    if role == "异常":
        raise ValueError("private error")
    try:
        _, runtime = _metadata("status")
        _metadata("bot", "list", runtime_id=runtime)
        _metadata("bot", "chats", "--bot", binding.bot_id, runtime_id=runtime)
        state = "available"
    except ValueError:
        state = "unavailable"
    return dict(kind="orca-bot", generation=generation, type=state,
                bot_id=binding.bot_id, chat_id=binding.chat_id, needs_review=2,
                pending=getattr(binding,"pending",None), claimed=getattr(binding,"claimed",None),
                watch=dict(state=getattr(binding,"state","running"), heartbeat_ns=1700000000000000001, run_id="private",
                           generation=generation, pid=getattr(binding,"pid",None),
                           last_error="private error" if repo == "b" else None))

FILE = ".dkitchen.toml"
def load(cwd):
    return read(cwd / FILE, cwd)
def read(path, root):
    return SimpleNamespace(repo=path.read_text(), labels=SimpleNamespace(awaiting_user="waiting"),
        roles=SimpleNamespace(verifier="Check", executor="Run", signature=lambda role: role + ": "),
        review=SimpleNamespace(verdict=lambda result: "Decision: " + result),
        status=SimpleNamespace(fields=["Task","Needs"], blocked="stuck", done="complete"))
def issue_number(url):
    return int(url.split("/")[-1])
def fields(body, cfg):
    return dict(line.split(": ",1) for line in body.splitlines()[:2] if ": " in line)
def signer(body, cfg):
    return "Run" if "Codex session:" in body else "User"
def valid_id(value):
    return value == "private"
def owner_references(body):
    return [line.split(": ")[1] for line in body.splitlines() if line.startswith("Codex owner: ")]
def valid_owner(value):
    if not valid_id(value):
        raise ValueError
    return value
def status_block(cfg):
    return "Task: started\\nNeeds: none"
`

const bot = (name, role = '设计') => ({ kind: 'orca-bot', role, host: 'here', generation: 3,
  bot_id: 'private-' + name, chat_id: 'private' })

test('one roster and status per round, one Home check per bot, no stale runtime or failed binding reuse', async t => {
  const { home } = kitchen(t)
  const names = ['设计甲', '设计乙', '新岗', '厨房设计']
  const rows = names.map((name, i) => ({ ...bot(name, name), repo: 'a', chat_id: 'private-' + i }))
  rows.push({ ...rows[0], repo: 'b' })
  writeFileSync(join(home, 'roles.jsonl'), rows.map(r => JSON.stringify(r)).join('\n'))
  writeFileSync(join(home, 'agents.json'), JSON.stringify({ agents: [] }))
  const child = spawn(python, ['-B', '-c', probe], {
    cwd: home, env: env(home), timeout: 5000
  })
  t.after(() => child.kill())
  const closed = once(child, 'close')
  let round = 0
  for await (const line of createInterface({ input: child.stdout })) {
    assert.doesNotMatch(line, /private|changed/)
    const sampled = Object.values(JSON.parse(line).rows)
    assert.equal(sampled.length, 5)
    const calls = readFileSync(join(home, 'calls'), 'utf8').trim().split('\n')
    writeFileSync(join(home, 'calls'), '')
    const unavailable = sampled.filter(row => row.type === 'unavailable')
    assert.equal(unavailable.length, [0, 2, 5, 0][round])
    const expected = ['bot list', 'status']
    if (round !== 2) expected.push(...names.map(name => 'bot chats --bot private-' + name), 'agent list')
    assert.deepEqual(calls.sort(), expected.sort())
    if (round === 0) writeFileSync(join(home, 'failed'), '')
    if (round === 1) {
      rmSync(join(home, 'failed'))
      writeFileSync(join(home, 'switched'), '')
    }
    if (round === 2) rmSync(join(home, 'switched'))
    if (++round === 4) child.stdin.end('ok\n')
    else child.stdin.write('ok\n')
  }
  assert.deepEqual(await closed, [0, null])
  assert.equal(round, 4)
})

for (const ack of [true, false]) {
  test(ack ? 'probe rediscovers local Bot bindings across kitchens until EOF' :
    'probe keeps watch data without Orca metadata and stops after a missing ACK', async t => {
    const home = realpathSync(mkdtempSync(join(tmpdir(), 'dkitchen-test-')))
    t.after(() => rmSync(home, { recursive: true, force: true }))
    writeFileSync(join(home, 'dkitchen.py'), fake)
    if (ack) {
      mkdirSync(join(home, '.orca/cli/bin'), { recursive: true })
      writeFileSync(join(home, '.orca/cli/bin/orca'), '#!/bin/sh\nexit 1\n', { mode: 0o700 })
    }
    const set = (repo, ...rows) => writeFileSync(join(home, repo + '.jsonl'),
      rows.map(row => JSON.stringify({ ...row, repo })).join('\n'))
    set('a', bot('设计甲'), { ...bot('异地', '异地'), host: 'elsewhere' }, { kind: 'native', role: '本地' })
    set('b', bot('设计乙'), bot('异常', '异常'))

    const child = spawn(python, ['-B', '-c', ack ? probe : probe.replace('ACK_TIMEOUT = 30', 'ACK_TIMEOUT = 0.2')], {
      cwd: home, env: env(home), timeout: 5000
    })
    t.after(() => child.kill())
    const closed = once(child, 'close')
    let diagnostics = ''
    child.stderr.on('data', chunk => { diagnostics += chunk })
    const frames = []
    for await (const line of createInterface({ input: child.stdout })) {
      assert.doesNotMatch(line, /private/)
      const { rows, elapsed_ms } = JSON.parse(line)
      assert.ok(Number.isSafeInteger(elapsed_ms) && elapsed_ms >= 0)
      frames.push(rows)
      if (!ack) continue
      if (frames.length === 1) {
        set('b', { kind: 'native', role: '设计' })
        set('c', bot('新岗'))
        child.stdin.write('ok\n')
      } else {
        child.stdin.end('ok\n')
      }
    }
    assert.deepEqual(await closed, [0, null], diagnostics)
    assert.equal(frames.length, ack ? 2 : 1)
    if (!ack) assert.equal(readFileSync(join(home, 'calls'), 'utf8'), 'bot list\nstatus\n')
    const names = rows => Object.values(rows).map(row => row.name).sort()
    const [a, b, failed] = ack ? ['设计甲', '设计乙', '异常'] : ['a · 设计', 'b · 设计', 'b · 异常']
    assert.deepEqual(names(frames[0]), [a, b, failed].sort())
    const key = Object.keys(frames[0]).find(k => frames[0][k].name === a)
    const { heartbeat_age, ...first } = frames[0][key]
    assert.ok(Number.isSafeInteger(heartbeat_age) && heartbeat_age > 0)
    assert.deepEqual(first, { name: a, kind: 'orca-bot', generation: 3, type: ack ? 'available' : 'unavailable',
      state: 'running', heartbeat_ns: '1700000000000000001', has_error: false, needs_review: 2 })
    assert.equal(Object.values(frames[0]).find(row => row.name === b).has_error, true)
    assert.deepEqual(Object.values(frames[0]).find(row => row.name === failed), { name: failed })
    if (ack) {
      assert.deepEqual(names(frames[1]), ['设计甲', '新岗'].sort())
      assert.equal(frames[1][key].name, '设计甲')
    }
  })
}

function sampleOnce(home, source = probe) {
  const result = spawnSync(python, ['-B', '-c', source], {
    cwd: home, env: env(home), input: '', timeout: 5000, encoding: 'utf8'
  })
  assert.equal(result.status, 0, result.stderr)
  assert.doesNotMatch(result.stdout, /private|\bpid\b/)
  return JSON.parse(result.stdout)
}

function kitchen(t) {
  const home = realpathSync(mkdtempSync(join(tmpdir(), 'kitchen-cache-')))
  t.after(() => rmSync(home, { recursive: true, force: true }))
  writeFileSync(join(home, 'dkitchen.py'), fake)
  mkdirSync(join(home, '.orca/cli/bin'), { recursive: true })
  writeFileSync(join(home, '.orca/cli/bin/orca'), '#!/bin/sh\nexit 1\n', { mode: 0o700 })
  const cache = {}
  let pid = 0
  return {
    home,
    register(repo, { waiting, comments, events, open, config = repo, state = 'running', stale = [] }) {
      const cwd = join(home, 'proc', String(++pid), 'cwd')
      mkdirSync(cwd, { recursive: true })
      writeFileSync(join(cwd, '.dkitchen.toml'), config)
      const row = { ...bot('厨房设计'), repo, state, pid, pending: 0, claimed: 1, chat_id: 'private-' + pid }
      const records = [
        { ...row, generation: 1, taken_at: stamp(1) },
        { ...row, taken_at: stamp(2) }, { ...row, taken_at: stamp(3) },
        { ...bot('新岗', '核查'), state: 'stopped', pid, repo }
      ]
      writeFileSync(join(home, pid + '.jsonl'), records.map(r => JSON.stringify(r)).join('\n'))
      function add(suffix, body) {
        if (body !== undefined) cache['rest:repos/' + repo + '/issues' + suffix] = { body, fresh: !stale.includes(body) }
      }
      add('?state=open&labels=waiting&per_page=100', waiting)
      add('?state=open&per_page=100&page=1', open)
      add('/comments?sort=updated&direction=desc&per_page=100&page=1', comments)
      add('/events?per_page=100&page=1', events)
    },
    sample(agents) {
      if (agents) writeFileSync(join(home, 'agents.json'), JSON.stringify(agents))
      writeFileSync(join(home, 'cache.json'), JSON.stringify(cache))
      const frame = sampleOnce(home, 'import sys\nsys.platform = "linux"\n' + probe.replace('/proc/', './proc/'))
      assert.ok(Object.values(frame.rows).some(row => row.name === '厨房设计'))
      return frame
    }
  }
}

const stamp = id => '2026-01-01T00:00:' + String(id).padStart(2, '0') + 'Z'
const at = id => Date.parse(stamp(id)) / 1000
const issue = (repo, number) => ({
  html_url: 'https://github.com/' + repo + '/issues/' + number,
  number, title: '  标题 \n\t ' + '字'.repeat(100), state: 'open', labels: [{ name: 'waiting' }]
})
const event = (repo, number, id, event) => ({ id, created_at: stamp(id), event, issue: issue(repo, number) })
const comment = (repo, number, id, body) => ({
  id, created_at: stamp(id), updated_at: stamp(id), author_association: 'OWNER',
  issue_url: 'https://api.github.com/repos/' + repo + '/issues/' + number,
  html_url: issue(repo, number).html_url + '#issuecomment-' + id, body
})
const report = state => 'Task: ' + state + '\nNeeds: none\n\nCodex session: private'
const claim = report('started') + '\nCodex owner: private'

test('hosts without local Bot roles make no Orca queries', t => {
  const { home } = kitchen(t)
  const rows = [{ ...bot('设计甲'), host: 'elsewhere', repo: 'org/a' }, { kind: 'native', repo: 'org/b', role: '设计' }]
  writeFileSync(join(home, 'roles.jsonl'), rows.map(r => JSON.stringify(r)).join('\n'))
  const result = sampleOnce(home)
  assert.deepEqual(result.rows, {})
  assert.deepEqual(result.projects, [])
  assert.equal(existsSync(join(home, 'calls')), false)
})

test('resolve a live watch cwd on this OS and reject a mismatched kitchen', async t => {
  const { home } = kitchen(t)
  const cwd = join(home, '厨房 private workspace')
  mkdirSync(cwd)
  writeFileSync(join(cwd, '.dkitchen.toml'), 'org/a')
  const child = spawn('/bin/sleep', ['20'], { cwd })
  t.after(() => child.kill())
  await once(child, 'spawn')
  const rows = ['org/a', 'org/b'].map(repo => ({ ...bot('厨房设计'), pid: child.pid, repo }))
  writeFileSync(join(home, 'roles.jsonl'), rows.map(r => JSON.stringify(r)).join('\n'))
  const cache = {}
  for (const { repo } of rows) {
    cache['rest:repos/' + repo + '/issues?state=open&labels=waiting&per_page=100'] =
      { fresh: true, body: [issue(repo, 7)] }
  }
  writeFileSync(join(home, 'cache.json'), JSON.stringify(cache))
  const { projects } = sampleOnce(home)
  assert.deepEqual(projects[0].waiting?.map(ticket => ticket.number), [7])
  assert.equal(projects[1].waiting, null)
})

test('chat activity follows the exact binding, independent of watch exit, without forwarding identity or text', t => {
  const { register, sample } = kitchen(t)
  register('org/a', { state: 'stopped' })
  const role = data => Object.values(data.rows).find(r => r.name === '厨房设计')
  const chat = { kind: 'chat', orcaSessionId: 'private-1', state: 'working',
    title: 'private', lastAssistantMessage: 'private', workspace: 'private' }
  assert.equal(role(sample()).activity, undefined)
  for (const state of ['working', 'waiting', 'blocked', 'done']) {
    const data = sample({ agents: [{ ...chat, state, mainAgentState: state },
      { ...chat, kind: 'terminal' }, { ...chat, orcaSessionId: 'private-other' }] })
    assert.equal(role(data).state, 'stopped')
    assert.equal(role(data).activity, state)
    assert.equal(Object.values(data.rows).find(r => r.name === '新岗').activity, undefined)
  }
  assert.equal(role(sample({ agents: [{ ...chat, orcaSessionId: 'orca_session_id:private-1' }] })).activity, 'working')
  for (const agents of [[], [chat, chat], [{ ...chat, state: 'bogus' }], [{ ...chat, kind: 'terminal' }],
    [{ ...chat, state: 'done', mainAgentState: 'working' }], [null]]) {
    assert.equal(role(sample({ agents })).activity, undefined)
  }
  assert.equal(role(sample({ agents: [chat], truncated: true })).activity, undefined)
})

test('enrich only matching activities using event metadata or fresh open issues, never PRs or other repos', t => {
  const { register, sample } = kitchen(t)
  const a = 'org/a', b = 'org/b'
  const label = (repo, title) => ({ ...event(repo, 8, 6, 'labeled'), issue: { ...issue(repo, 8), title } })
  register(a, { comments: [comment(a, 8, 7, claim), comment(a, 9, 5, report('stuck'))],
    events: [label(a, '新标题  \n' + '长'.repeat(90)), { ...label(a, 'old'), id: 4, created_at: stamp(4) }],
    open: [{ ...issue(a, 9), title: '另一项' }] })
  register(b, { comments: [comment(b, 8, 7, claim)], events: [label(a, 'private'),
    { ...label(b, 'private'), id: 12, issue: { ...issue(b, 8), title: 'private', pull_request: {} } }] })
  const stale = [issue('org/c', 8)]
  register('org/c', { comments: [comment('org/c', 8, 7, claim)], open: stale, stale: [stale] })
  const [first, second, third] = sample().projects
  assert.equal(first.events.length, 2)
  assert.equal(first.events[0].title, '新标题 ' + '长'.repeat(90))
  assert.equal(first.events[1].title, '另一项')
  assert.equal(second.events[0].title, undefined)
  assert.equal(third.events[0].title, undefined)
})

test('probe scopes waiting to fresh open issues, and preserves unknown projects during watch restarts', t => {
  const { register, sample } = kitchen(t)
  const ticket = issue('org/a', 4)
  register('org/a', { waiting: [ticket, ticket, { ...issue('org/a', 5), state: 'closed' },
    { ...issue('org/a', 6), pull_request: {} }, { ...issue('org/a', 7), labels: [] }], comments: [], events: [] })
  register('org/b', { waiting: [] })
  const stale = []
  register('org/c', { waiting: stale, stale: [stale] })
  register('org/d', { waiting: Array(100).fill(issue('org/d', 1)) })
  register('org/e', { waiting: [ticket] })
  register('org/f', { waiting: [], config: 'org/a' })
  register('org/g', { waiting: [], state: 'stopped' })
  register('org/h', {})
  const { rows, projects } = sample()
  const row = Object.values(rows).find(r => r.name === '厨房设计')
  assert.deepEqual([row.queued, row.claimed, row.taken_at], [0, 1, at(2)])
  assert.deepEqual(projects[0], { repo: 'org/a', name: '厨房', events: [], partial: false,
    waiting: [{ number: 4, title: '标题 ' + '字'.repeat(77) }], waitingAt: 123.5 })
  assert.deepEqual(projects[1].waiting, [])
  assert.equal(projects[1].waitingAt, 123.5)
  for (const project of projects.slice(2)) {
    assert.equal(project.waiting, null)
    assert.equal(project.waitingAt, undefined)
    assert.equal(project.events, null)
    assert.equal(project.partial, true)
  }
})

test('probe flags full cache pages only when unseen rows could change the latest three tickets', t => {
  const { register, sample } = kitchen(t)
  const events = Array.from({ length: 100 }, (_, id) => ({
    id, event: 'labeled', created_at: stamp(id === 50 ? 10 : 20)
  }))
  register('org/empty', { events, comments: [] })
  for (const third of [9, 10, 11]) {
    const repo = 'org/test' + third
    register(repo, { events, comments: [
      comment(repo, 1, 15, claim), comment(repo, 2, 14, claim), comment(repo, 3, third, claim)
    ] })
  }
  const repo = 'org/repeated'
  register(repo, {
    comments: Array.from({ length: 100 }, (_, id) => ({
      ...comment(repo, 1, id, ''), created_at: stamp(9), updated_at: stamp(10)
    })),
    events: [event(repo, 1, 15, 'closed'), event(repo, 1, 14, 'reopened'), event(repo, 2, 13, 'closed')]
  })
  const { projects } = sample()
  assert.deepEqual(projects.map(p => p.events.length), [0, 3, 3, 3, 2])
  assert.deepEqual(projects.map(p => p.partial), [true, true, false, false, true])
})

test('probe merges signed reports, claims and ticket verdicts with closures by repository and time', t => {
  const { register, sample } = kitchen(t)
  const a = 'org/a', b = 'org/b'
  const pr = comment(a, 9, 25, report('stuck'))
  const pass = 'Check: tested\nDecision: pass'
  const changes = 'Check: tested\nDecision: changes'
  const old = comment(a, 2, 3, pass)
  register(a, { comments: [
    { ...pr, html_url: pr.html_url.replace('/issues/', '/pull/') },
    { ...comment(a, 8, 24, pass), author_association: 'NONE' },
    { ...comment(a, 7, 23, claim), updated_at: stamp(24) },
    comment(a, 6, 22, 'Check: tested\nQuoted\nDecision: pass'), comment(a, 5, 21, report('started')),
    comment(b, 4, 20, report('complete')), comment(a, 3, 19, report('stuck')),
    { ...old, body: changes, updated_at: stamp(17) }, comment(a, 3, 16, report('stuck')),
    comment(a, 3, 15, claim), old, comment(a, 1, 2, pass)
  ], events: [
    { ...event(a, 10, 25, 'closed'), issue: { pull_request: {} } },
    event(a, 1, 18, 'reopened'), event(a, 1, 12, 'closed'), event(a, 11, 1, 'closed')
  ] })
  register(b, { comments: [
    comment(b, 1, 13, report('complete')), comment(b, 2, 12, pass), comment(b, 3, 11, claim),
    comment(b, 1, 10, report('stuck'))
  ] })
  const stale = [comment('org/c', 1, 20, pass)]
  register('org/c', { comments: stale, stale: [stale], events: [event('org/c', 1, 4, 'closed')] })
  const { projects } = sample()
  assert.deepEqual(sample().projects, projects)
  const [first, second, third] = projects
  assert.deepEqual(first.events, [
    { number: 1, kind: 'reopened', at: at(18), role: '', title: '标题 ' + '字'.repeat(100) },
    { number: 2, kind: 'changes', at: at(17), role: 'Check' },
    { number: 3, kind: 'blocked', at: at(16), role: 'Run' }
  ])
  assert.deepEqual(second.events, [
    { number: 1, kind: 'done', at: at(13), role: 'Run' },
    { number: 2, kind: 'pass', at: at(12), role: 'Check' },
    { number: 3, kind: 'claimed', at: at(11), role: 'Run' }
  ])
  assert.deepEqual(third.events, [{ number: 1, kind: 'closed', at: at(4), role: '', title: '标题 ' + '字'.repeat(100) }])
  assert.deepEqual(projects.map(p => p.partial), [false, true, true])
})
