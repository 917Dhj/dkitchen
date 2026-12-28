import { spawn } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const probe = readFileSync(new URL('./probe.py', import.meta.url), 'utf8')
// Resolve the interpreter in ding's pipx environment, without importing from the working directory.
const command = 'ding=$(readlink -f "$HOME/.local/bin/ding") && exec "${ding%/*}/python" -IBu -c ' +
  "'" + probe.replaceAll("'", "'\\''") + "'"

export function readConfig() {
  const file = join(homedir(), '.config', 'dkitchen-orca', 'config.json')
  const { host } = JSON.parse(readFileSync(file, 'utf8'))
  if (typeof host !== 'string' || !/^[a-zA-Z0-9_][\w.-]*$/.test(host)) {
    throw new Error('Invalid dkitchen configuration')
  }
  return { host }
}

export function openSSH({ host }) {
  return spawn('/usr/bin/ssh', [
    '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
    '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
    '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no', '--', host, command
  ])
}
