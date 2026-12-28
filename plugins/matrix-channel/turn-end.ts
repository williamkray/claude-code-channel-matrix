import { execFileSync } from 'node:child_process'
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

export const SESSIONS_DIR = 'sessions'
export const TURN_END_SIGNAL = 'SIGUSR2' as const

/** <channelsDir>/sessions/<claudePid>.pid */
export function registrationPath(channelsDir: string, claudePid: number): string {
  return join(channelsDir, SESSIONS_DIR, `${claudePid}.pid`)
}

/** Register serverPid as the channel server of claudePid's session. Returns an unregister fn. */
export function registerSession(channelsDir: string, claudePid: number, serverPid: number): () => void {
  const path = registrationPath(channelsDir, claudePid)
  try {
    mkdirSync(join(channelsDir, SESSIONS_DIR), { recursive: true })
    writeFileSync(path, String(serverPid))
  } catch {}
  return () => {
    try {
      if (parseInt(readFileSync(path, 'utf8'), 10) === serverPid) rmSync(path, { force: true })
    } catch {}
  }
}

/** Parent pid from /proc/<pid>/stat (from `ps` on macOS, which has no /proc), or null on any error. */
export function parentPid(pid: number, procRoot = '/proc'): number | null {
  try {
    if (process.platform === 'darwin' && procRoot === '/proc') {
      const out = execFileSync('/bin/ps', ['-o', 'ppid=', '-p', String(pid)], { encoding: 'utf8' })
      return parseInt(out, 10) || null
    }
    const stat = readFileSync(join(procRoot, String(pid), 'stat'), 'utf8')
    const rest = stat.slice(stat.lastIndexOf(')') + 1).trim().split(/\s+/)
    const ppid = parseInt(rest[1] ?? '', 10)
    return Number.isNaN(ppid) ? null : ppid
  } catch {
    return null
  }
}

export interface FindOpts { procRoot?: string; maxDepth?: number; isAlive?: (pid: number) => boolean }

function defaultIsAlive(pid: number): boolean {
  try { process.kill(pid, 0); return true } catch (e) { return (e as any)?.code === 'EPERM' }
}

/** Find the live channel server registered by the nearest ancestor of startPid. */
export function findSessionServer(channelsDir: string, startPid: number, opts: FindOpts = {}): number | null {
  const procRoot = opts.procRoot ?? '/proc'
  const maxDepth = opts.maxDepth ?? 8
  const isAlive = opts.isAlive ?? defaultIsAlive
  let cur = parentPid(startPid, procRoot)
  for (let depth = 0; depth < maxDepth && cur !== null && cur > 1; depth++) {
    let server = NaN
    try { server = parseInt(readFileSync(registrationPath(channelsDir, cur), 'utf8'), 10) } catch {}
    if (!Number.isNaN(server) && isAlive(server) && parentPid(server, procRoot) === cur) return server
    cur = parentPid(cur, procRoot)
  }
  return null
}
