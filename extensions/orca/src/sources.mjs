import { spawn } from 'node:child_process'
import { existsSync, readFileSync, readdirSync, realpathSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, isAbsolute, join } from 'node:path'

const probe = readFileSync(new URL('./probe.py', import.meta.url), 'utf8')
// Resolve the interpreter in ding's pipx environment, without importing from the working directory.
const command = 'ding=$(readlink -f "$HOME/.local/bin/ding") && exec "${ding%/*}/python" -IBu -c ' +
  "'" + probe.replaceAll("'", "'\\''") + "'"

export function readSources(home = homedir()) {
  const local = { local: true }
  const file = join(home, '.config', 'dkitchen-orca', 'config.json')
  try {
    const { host } = JSON.parse(readFileSync(file, 'utf8'))
    if (typeof host === 'string' && /^[a-zA-Z0-9_][\w.-]*$/.test(host)) return [local, { host }]
  } catch (error) {
    if (error.code === 'ENOENT') return [local]
  }
  return [local, { error: '请检查 ~/.config/dkitchen-orca/config.json 后重载插件' }]
}

function entries(dir) {
  try {
    return readdirSync(dir)
  } catch (error) {
    if (error.code === 'ENOENT') return []
    throw error
  }
}

// Resolve the ding script, never the Python symlink inside its virtual environment.
export function localPython(home, path) {
  const library = join(home, 'Library/Python')
  const versions = entries(library).filter(v => /^3\.\d+$/.test(v))
    .sort((a, b) => b.localeCompare(a, 'en', { numeric: true }))
  const dirs = [join(home, '.local/bin'), join(home, '.venvs/dkitchen/bin'),
    ...path.split(':').filter(isAbsolute), '/opt/homebrew/bin', '/usr/local/bin',
    ...versions.map(v => join(library, v, 'bin'))]
  for (const dir of new Set(dirs)) {
    try {
      const ding = realpathSync(join(dir, 'ding'))
      const stat = statSync(ding)
      if (!stat.isFile() || stat.size > 16384) continue
      const script = readFileSync(ding, 'utf8')
      if (!script.includes('from dkitchen.ding import main')) continue
      const interpreter = /^#!(\/[^\n]+\/python(?:3(?:\.\d+)?)?)\r?\n/.exec(script)?.[1]
      if (interpreter && existsSync(interpreter)) return interpreter
      // pip uses a shell wrapper when the interpreter path contains spaces.
      const python = join(dirname(ding), 'python')
      if (existsSync(python)) return python
    } catch (error) {
      if (error.code !== 'ENOENT' && error.code !== 'ENOTDIR') throw error
    }
  }
}

export function connect({ local, host }) {
  if (local) {
    const home = homedir()
    const state = process.env.XDG_STATE_HOME || join(home, '.local/state')
    if (!entries(join(state, 'ding/roles')).some(name => name.endsWith('.jsonl'))) return null
    const path = process.env.PATH || '/usr/bin:/bin'
    const python = localPython(home, path)
    if (!python) throw new Error('Missing local ding')
    const cli = process.env.ORCA_CLI_COMMAND
    const PATH = [cli && isAbsolute(cli) && dirname(cli), join(home, '.orca/cli/bin'),
      '/Applications/Orca.app/Contents/Resources/bin', path].filter(Boolean).join(':')
    // Allow a user-site pip install while excluding PYTHONPATH and the project directory.
    return spawn(python, ['-EBu', '-c', probe], { cwd: '/', env: { ...process.env, PATH } })
  }
  return spawn('/usr/bin/ssh', [
    '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
    '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
    '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no', '--', host, command
  ])
}
