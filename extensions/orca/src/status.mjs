const watchStates = new Set(['running', 'stopped', 'starting', 'stopping', 'stale', 'error'])
const kinds = new Set(['claimed', 'blocked', 'done', 'pass', 'changes', 'closed', 'reopened'])
const repository = /^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\/(?!\.{1,2}$)[\w.-]{1,100}$/i
const positive = value => Number.isSafeInteger(value) && value > 0

function display(value, limit) {
  if (typeof value !== 'string') return ''
  const line = value.replace(/[\s\p{Cc}\p{Cs}\p{Bidi_Control}]+/gu, ' ').trim()
  return Array.from(line).slice(0, limit).join('')
}

export function valid(row) {
  return row?.kind === 'orca-bot' && Number.isSafeInteger(row.generation) &&
    watchStates.has(row.state) &&
    typeof row.has_error === 'boolean' &&
    (row.state !== 'running' || typeof row.heartbeat_ns === 'string' && /^[1-9]\d*$/.test(row.heartbeat_ns))
}

function localTime(ms) {
  return new Date(ms).toTimeString().slice(0, 8)
}

function compactTitle(title, { repo, name }, number) {
  let short = title
  const prefix = /^(?:\[([^\]]+)\]|【([^】]+)】|(.+?)(?=[:：]| [·—-] | #\d+)) *(?:[:：] *|[·—-] )?/.exec(title)
  const tag = prefix?.slice(1).find(Boolean)
  if (tag && [repo, repo.split('/')[1], name].some(value => value.toLowerCase() === tag.toLowerCase())) {
    short = short.slice(prefix[0].length)
  }
  const ticket = /^#(\d+)(?:[:：·] *| +)/.exec(short)
  if (ticket?.[1] === String(number)) short = short.slice(ticket[0].length)
  // Keep model names, experiment IDs and run numbers, even in a parenthetical.
  return short.replace(/^(.{8,})（[^A-Za-z\p{N}（）]{6,}）$/u, '$1').trim() || title
}

function overview(sources, now) {
  const repos = new Map(), latest = new Map()
  let activityPartial = !sources.length
  for (const source of sources) {
    const repo = source?.repo
    if (typeof repo !== 'string' || !repository.test(repo)) {
      repos.set('', { repo: '', name: '未知项目', waiting: null })
      activityPartial = true
      continue
    }
    const key = repo.toLowerCase()
    const project = repos.get(key) ?? { repo, name: display(source.name, 64) || repo.split('/')[1], waiting: null }
    repos.set(key, project)
    // Each host caches a complete list. An older copy must not resurrect a resolved ticket.
    const checked = Number.isFinite(source.waitingAt) ? source.waitingAt : 0
    if ((!project.waiting || checked > project.checked) &&
        Array.isArray(source.waiting) && source.waiting.every(ticket => positive(ticket?.number))) {
      project.checked = checked
      project.waiting = new Map()
      for (const { number, title } of source.waiting) {
        project.waiting.set(number, { number, title: display(title, 80) })
      }
    }

    const events = Array.isArray(source.events) ? source.events : null
    if (source.partial !== false || !events) activityPartial = true
    for (const event of events ?? []) {
      if (!kinds.has(event?.kind) || !positive(event.number) || !positive(event.at) || event.at > now / 1000) {
        activityPartial = true
        continue
      }
      const { at, number, kind, role } = event
      const id = key + '#' + number
      if (!latest.has(id) || at > latest.get(id).at) {
        const entry = { repo: project.repo, project: project.name, number, kind, role: display(role, 32), at }
        const title = display(event.title, 256)
        if (title) {
          entry.title = title
          entry.shortTitle = compactTitle(title, project, number)
        }
        latest.set(id, entry)
      }
    }
  }
  const projects = Array.from(repos.values(), ({ repo, name, waiting }) =>
    ({ repo, name, waiting: waiting && Array.from(waiting.values()) }))
  const activities = Array.from(latest.values()).sort((a, b) => b.at - a.at).slice(0, 3)
  return { projects, activities, activityPartial }
}

export function summarize({ rows, projects, error }, previous, now) {
  const stopped = new Map()
  const states = []
  const counts = { 工作中: 0, 等待回应: 0, 待命: 0, 异常: 0, 状态待确认: 0 }
  const faults = new Set()
  let invalid = 0, reviews = 0, unavailable = 0
  const details = Object.entries(rows ?? {}).map(([key, row]) => {
    const name = display(row?.name, 80) || '未命名岗位'
    if (!valid(row)) {
      states.push('unknown')
      invalid++
      counts.状态待确认++
      return { name, detail: [row?.source, '等待重新查询'].filter(Boolean).join(' · '), state: '状态待确认', tone: 'warning' }
    }
    const { state, activity, generation, heartbeat_ns, heartbeat_age, has_error, needs_review, taken_at } = row
    states.push(state)
    const notes = []
    if (state === 'stale') notes.push('心跳过期')
    if (has_error || state === 'error') notes.push('收信出错')
    for (const note of notes) faults.add(note)

    let label = '状态待确认', tone = 'warning'
    if (activity === 'working') {
      label = '工作中'
      tone = 'working'
    } else if (activity === 'waiting' || activity === 'blocked') {
      label = '等待回应'
      tone = 'waiting'
    } else if (notes.length) {
      label = '异常'
      tone = 'danger'
    } else if (activity === 'done' && state === 'running') {
      label = '待命'
      tone = 'success'
    } else if (activity === 'done' && state === 'stopped') {
      // A new heartbeat or a handoff breaks the sequence, even between two stopped samples.
      const prior = previous?.stopped.get(key)
      const since = prior?.generation === generation && prior.heartbeat_ns === heartbeat_ns
        ? prior.since : now
      stopped.set(key, { generation, heartbeat_ns, since })
      if (now - since >= 60000) notes.push('收信未恢复')
    }
    counts[label]++

    if (row.source) notes.unshift(row.source)
    if (positive(taken_at) && taken_at <= now / 1000) {
      const date = new Date(taken_at * 1000)
      const day = [date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, '0')).join('/')
      notes.push(`${day} ${date.toTimeString().slice(0, 5)} 接岗`)
    }
    if (positive(row.queued)) notes.push(`排队 ${row.queued}`)
    if (positive(row.claimed)) notes.push(`已领取 ${row.claimed}`)
    if (positive(needs_review)) {
      reviews += needs_review
      notes.push(`待核对 ${needs_review}`)
    }
    if (row.type !== 'available') {
      unavailable++
      notes.push(row.type === 'unavailable' ? 'Orca 不可用' : 'Orca 状态未知')
    }
    const heartbeat = Number.isSafeInteger(heartbeat_age) && heartbeat_age >= 0
      ? (row.receivedAt ?? now) / 1000 - heartbeat_age : undefined
    return { name, detail: notes.join(' · '), heartbeat, state: label, tone }
  })

  const total = details.length
  const stamp = localTime(now)
  const lastSuccess = total && !invalid && !error ? now : previous?.lastSuccess
  const data = overview(total && Array.isArray(projects) ? projects : [], now)
  const known = data.projects.filter(project => project.waiting !== null)
  const count = known.reduce((n, project) => n + project.waiting.length, 0)
  const incomplete = !known.length || known.length < data.projects.length
  let summary = Object.entries(counts).filter(([, n]) => n).map(([label, n]) => `${n} 个${label}`).join(' · ')
  if (reviews) summary += ` · ${reviews} 条待核对`
  const snapshot = { rows: details, stamp, summary, ...data }
  const item = { text: 'Kitchen', tone: 'neutral', tooltip: '' }
  if (!total || (invalid === total && !known.length && !data.activities.length)) {
    let reason = error || (total ? '岗位状态未知' : '未发现已绑定的岗位')
    if (lastSuccess && (error || total)) reason += ` · 上次成功 ${localTime(lastSuccess)}`
    item.tooltip = snapshot.error = reason
  } else {
    const hints = []
    if (error) hints.push(snapshot.notice = error)
    if (count) hints.push(`${incomplete || error ? '已知 ' : ''}${count} 张等你回应`)
    else if (incomplete) hints.push('待回应工单信息不全')
    if (incomplete && known.length) hints.push(`已查 ${known.length}/${data.projects.length} 个项目`)
    hints.push(summary, ...faults)
    if (unavailable) hints.push('Orca 状态异常')
    item.tooltip = hints.join(' · ')
    const attention = error || counts.等待回应 || counts.状态待确认 || faults.size || count || incomplete || reviews || unavailable
    item.tone = counts.异常 === total ? 'danger' : attention ? 'warning' : 'success'
  }
  return { item, snapshot, states, stopped, lastSuccess }
}
