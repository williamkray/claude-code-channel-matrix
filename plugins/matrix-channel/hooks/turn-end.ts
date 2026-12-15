#!/usr/bin/env bun
/**
 * Claude Code Stop hook: when the main agent's turn ends, tell this session's Matrix channel server to
 * release its typing indicator. Finds the server via the registration file it writes under
 * <channels dir>/sessions/<claude pid>.pid and sends it SIGUSR2. Never blocks or fails: exits 0.
 */
import { homedir } from 'node:os'
import { join } from 'node:path'
import { findSessionServer, TURN_END_SIGNAL } from '../turn-end'

try {
  const channelsDir = process.env.MATRIX_CHANNELS_DIR
    ?? join(process.env.CLAUDE_CONFIG_DIR ?? join(homedir(), '.claude'), 'channels', 'matrix')
  const server = findSessionServer(channelsDir, process.pid)
  if (server !== null) process.kill(server, TURN_END_SIGNAL)
} catch (e) {
  console.error('matrix turn-end hook:', e)
}
process.exit(0)
