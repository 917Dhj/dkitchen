import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { lstat, mkdir, mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { promisify } from 'node:util'

const flags = ['swiftc', '-O', '-swift-version', '6']

export async function prepareHelper({
  log, onBuild, signal, rebuild = false, run = promisify(execFile),
  source = new URL('../native/Peek.swift', import.meta.url),
  cache = join(homedir(), 'Library', 'Caches', 'dkitchen-orca')
}) {
  const swift = await readFile(source)
  signal?.throwIfAborted()
  const key = createHash('sha256').update(JSON.stringify([process.arch, ...flags])).update(swift).digest('hex')
  const dir = join(cache, key)
  const executable = join(dir, 'KitchenPeek')
  try {
    const file = await lstat(executable)
    if (!rebuild && file.isFile() && file.size && (file.mode & 0o100)) {
      log('KitchenPeek cache hit')
      return executable
    }
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
  }

  onBuild()
  const start = Date.now()
  log('KitchenPeek build started')
  try {
    await run('/usr/bin/xcode-select', ['-p'], { signal, timeout: 5000 })
  } catch {
    signal?.throwIfAborted()
    throw Object.assign(new Error('请在终端运行 xcode-select --install，安装完成后点击重试'), { code: 'NO_TOOLS' })
  }

  // Compile exactly the bytes we hashed. Publish only a completed executable.
  await mkdir(dir, { recursive: true, mode: 0o700 })
  const stage = await mkdtemp(join(dir, 'build-'))
  try {
    const input = join(stage, 'Peek.swift')
    const output = join(stage, 'KitchenPeek')
    await writeFile(input, swift)
    await run('/usr/bin/xcrun', [...flags, input, '-o', output], { signal, timeout: 180000 })
    signal?.throwIfAborted()
    await rename(output, executable)
    log('KitchenPeek build ready ' + (Date.now() - start) + 'ms')
    return executable
  } finally {
    await rm(stage, { recursive: true, force: true })
  }
}
