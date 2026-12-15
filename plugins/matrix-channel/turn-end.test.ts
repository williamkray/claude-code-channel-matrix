import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { findSessionServer, parentPid, registerSession, registrationPath, TURN_END_SIGNAL } from './turn-end'

let root: string, proc: string, dir: string
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'turn-end-'))
  proc = join(root, 'proc')
  dir = join(root, 'channels')
  mkdirSync(proc)
})
afterEach(() => rmSync(root, { recursive: true, force: true }))

function proc_(pid: number, ppid: number, comm = 'bun x') {
  mkdirSync(join(proc, String(pid)), { recursive: true })
  writeFileSync(join(proc, String(pid), 'stat'), `${pid} (${comm}) S ${ppid} 1 1 0`)
}
function reg(claude: number, server: number | string) {
  mkdirSync(join(dir, 'sessions'), { recursive: true })
  writeFileSync(registrationPath(dir, claude), String(server))
}
const alive = () => true

describe('parentPid', () => {
  test('parses normal and tricky comm', () => {
    proc_(10, 5)
    proc_(11, 6, 'weird ) name')
    expect(parentPid(10, proc)).toBe(5)
    expect(parentPid(11, proc)).toBe(6)
  })
  test('null for missing pid', () => expect(parentPid(999, proc)).toBeNull())
})

describe('findSessionServer', () => {
  beforeEach(() => {
    proc_(100, 90); proc_(90, 80); proc_(80, 1); proc_(200, 80)
  })
  test('finds server through intermediate sh', () => {
    reg(80, 200)
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: alive })).toBe(200)
  })
  test('stale registration (server ppid mismatch) -> null', () => {
    proc_(200, 77)
    reg(80, 200)
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: alive })).toBeNull()
  })
  test('stale registration continues to valid higher ancestor', () => {
    proc_(200, 77); proc_(300, 70); proc_(80, 70); proc_(70, 1)
    reg(80, 200)
    reg(70, 300)
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: alive })).toBe(300)
  })
  test('dead server -> null', () => {
    reg(80, 200)
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: () => false })).toBeNull()
  })
  test('garbage registration skipped', () => {
    reg(80, 'abc')
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: alive })).toBeNull()
  })
  test('no registration -> null', () => {
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: alive })).toBeNull()
  })
  test('stops at pid 1', () => {
    reg(1, 200)
    expect(findSessionServer(dir, 100, { procRoot: proc, isAlive: alive })).toBeNull()
  })
})

describe('registerSession', () => {
  test('writes and unregisters', () => {
    const un = registerSession(dir, 80, 200)
    expect(readFileSync(registrationPath(dir, 80), 'utf8')).toBe('200')
    un()
    expect(existsSync(registrationPath(dir, 80))).toBe(false)
  })
  test('does not remove overwritten file', () => {
    const un = registerSession(dir, 80, 200)
    writeFileSync(registrationPath(dir, 80), '201')
    un()
    expect(readFileSync(registrationPath(dir, 80), 'utf8')).toBe('201')
  })
})

test('signal constant', () => expect(TURN_END_SIGNAL).toBe('SIGUSR2'))
