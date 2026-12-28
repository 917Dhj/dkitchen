import { spawn } from 'node:child_process'
import { prepareHelper } from './helper.mjs'
import { openSSH, readConfig } from './ssh.mjs'
import { summarize } from './status.mjs'

const timeout = 35000
const maxFrameBytes = 1024 * 1024
let stop

export default function activate(orca) {
  const peek = popover(orca)
  let config
  try {
    config = readConfig()
  } catch {
    const error = '请检查 ~/.config/dkitchen-orca/config.json 后重载插件'
    const { item, snapshot } = summarize({ error }, null, Date.now())
    peek.update(snapshot, item)
    stop = peek.close
    return
  }
  const disconnect = start(orca, config, openSSH, peek.update)
  stop = () => {
    disconnect()
    peek.close()
  }
}

export function deactivate() {
  stop?.()
  stop = undefined
}

export function popover(orca, launch = spawn, prepare = prepareHelper) {
  const controller = new AbortController()
  const { signal } = controller
  let helper, latest, item, hint
  let opening = false, requested = false, rebuild = false

  function refresh() {
    if (item && !signal.aborted) update(orca, hint ?? item)
  }

  function send() {
    if (!helper?.stdin.writable || !latest || signal.aborted) return
    helper.stdin.write(JSON.stringify({ show: requested, ...latest }) + '\n')
    requested = false
  }

  function onBuild() {
    hint = { text: 'Kitchen · 构建中', tone: 'neutral', tooltip: '正在本机编译浮窗，点击后将在就绪时打开' }
    refresh()
  }

  async function open() {
    if (opening || signal.aborted) return
    opening = true
    try {
      const executable = await prepare({ signal, onBuild, rebuild, log: line => orca.log(line) })
      if (signal.aborted) return
      const child = launch(executable, [], { stdio: ['pipe', 'pipe', 'ignore'] })
      helper = child
      rebuild = false
      hint = undefined
      child.on('error', error => orca.log('KitchenPeek failed ' + error.code))
      child.stdin.on('error', error => orca.log('KitchenPeek input failed ' + error.code))
      child.stdout.on('data', chunk => {
        if (chunk.toString().includes('shown')) orca.log('KitchenPeek shown')
      })
      child.on('close', code => {
        if (helper !== child || signal.aborted) return
        helper = null
        if (code !== 0) {
          rebuild = true
          hint = { text: 'Kitchen · 浮窗异常', tone: 'warning', tooltip: '浮窗未能运行，点击重新构建' }
          refresh()
        }
      })
      send()
    } catch (error) {
      if (signal.aborted) return
      orca.log('KitchenPeek build failed ' + (error.code ?? 'unknown'))
      const tooltip = error.code === 'NO_TOOLS' ? error.message : '请检查 Swift 6 工具链、macOS SDK 和缓存目录权限，点击重试'
      hint = { text: 'Kitchen · 构建失败', tone: 'warning', tooltip }
    } finally {
      opening = false
      refresh()
    }
  }

  // Orca needs activation and command registration to finish before a cold Swift build can.
  orca.commands.register('overview', () => {
    requested = true
    if (helper) send()
    else void open()
  })
  void open()
  return {
    update(snapshot, status) {
      latest = snapshot
      item = status
      refresh()
      send()
    },
    close() {
      controller.abort()
      helper?.stdin.end()
    }
  }
}

async function update(orca, item) {
  try {
    await orca.host.call('statusBar.update', { id: 'watch', visible: true, ...item })
  } catch {
    orca.log('statusBar.update failed')
  }
}

export function start(orca, config, connect, onSnapshot) {
  let previous, active, retry, watchdog
  let delay = 2000
  let attempt = 0

  function show(result) {
    previous = summarize(result, previous, Date.now())
    onSnapshot(previous.snapshot, previous.item)
  }

  function disconnect() {
    clearTimeout(watchdog)
    const child = active
    active = null
    child?.kill('SIGKILL')
  }

  function listen() {
    const child = connect(config)
    active = child
    attempt++
    let pending = ''
    let failure = 'SSH 连接已断开'
    let lastValid

    function reconnect(reason) {
      if (active !== child) return
      disconnect()
      show({ error: `${reason}，${delay / 1000} 秒后重连` })
      orca.log(`SSH #${attempt} ${reason} · retry ${delay}ms`)
      retry = setTimeout(listen, delay)
      delay = Math.min(60000, delay * 2)
    }

    function armTimeout() {
      lastValid = Date.now()
      clearTimeout(watchdog)
      watchdog = setTimeout(() => reconnect('35 秒未收到有效状态'), timeout)
    }

    function receive(line) {
      // A sleeping Mac can resume with old data already queued on the socket.
      if (Date.now() - lastValid >= timeout) return reconnect('35 秒未收到有效状态')
      let sample
      try {
        sample = JSON.parse(line)
      } catch {
        return reconnect('远端返回无效')
      }
      if (!sample?.rows || typeof sample.rows !== 'object' || Array.isArray(sample.rows) ||
          !Array.isArray(sample.projects) || !Number.isSafeInteger(sample.elapsed_ms)) return reconnect('远端返回无效')
      show({ rows: sample.rows, projects: sample.projects })
      if (!previous.states.length || previous.states.some(state => state !== 'unknown')) {
        armTimeout()
        delay = 2000
      }
      child.stdin.write('ok\n')
      orca.log(`SSH #${attempt} ${sample.elapsed_ms}ms ${previous.states.join('/')} ${previous.item.tone}`)
    }

    child.on('error', () => reconnect('SSH 启动失败'))
    child.on('close', () => reconnect(failure))
    child.stdin.on('error', () => reconnect(failure))
    child.stderr.on('data', chunk => {
      if (/permission denied/i.test(chunk)) failure = 'SSH 认证失败'
      if (/timed out/i.test(chunk)) failure = 'SSH 超时'
    })
    child.stdout.setEncoding('utf8')
    child.stdout.on('data', chunk => {
      if (active !== child) return
      const lines = (pending + chunk).split('\n')
      pending = lines.pop()
      for (const line of lines) {
        if (active !== child) return
        if (Buffer.byteLength(line) > maxFrameBytes) return reconnect('远端返回过长')
        receive(line)
      }
      if (Buffer.byteLength(pending) > maxFrameBytes) reconnect('远端返回过长')
    })
    armTimeout()
  }

  show({ error: '正在连接' })
  listen()
  return () => {
    clearTimeout(retry)
    disconnect()
  }
}
