#!/usr/bin/env bun
/**
 * Claude Code hook: mirror subagent activity into Matrix threads.
 *
 *   PreToolUse(Agent)            -> post a thread root: agent type, requested model, description
 *   PostToolUse(Agent) completed -> post the report + resolved model/tokens/duration into the thread, react ✅
 *   PostToolUse(Agent) async     -> note the resolved model; completion is handled by SubagentStop
 *   PreToolUse(SubagentHandback) -> stash a background agent's report (last_assistant_message omits it)
 *   SubagentStop                 -> post a background agent's report into its thread, react ✅
 *
 * Only active when MATRIX_ROOM_IDS is set (i.e. launched via claude-matrix). Never blocks or fails
 * the tool call: every error is logged to stderr and the hook exits 0.
 */
import { existsSync, readFileSync, writeFileSync, mkdirSync, unlinkSync, readdirSync, statSync, rmSync } from 'node:fs'
import { join } from 'node:path'
import { homedir } from 'node:os'
import { markdownToHtml } from '../format'

const CHANNELS_DIR = process.env.MATRIX_CHANNELS_DIR
  ?? join(process.env.CLAUDE_CONFIG_DIR ?? join(homedir(), '.claude'), 'channels', 'matrix')
const STATE_ROOT = join(process.env.CLAUDE_PLUGIN_DATA ?? CHANNELS_DIR, 'subagent-threads')
const MAX_REPORT = 3500
const STALE_MS = 24 * 3600_000

type Json = Record<string, any>

function loadEnvFile(): Json {
  const env: Json = {}
  const p = join(CHANNELS_DIR, '.env')
  if (!existsSync(p)) return env
  for (const raw of readFileSync(p, 'utf-8').split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#') || !line.includes('=')) continue
    const i = line.indexOf('=')
    env[line.slice(0, i).trim()] = line.slice(i + 1).trim()
  }
  return env
}

const fileEnv = loadEnvFile()
const cfg = (k: string): string | undefined => process.env[k] || fileEnv[k]

const ROOM = process.env.MATRIX_ROOM_IDS?.split(',')[0]?.trim()
const HS = cfg('MATRIX_HOMESERVER_URL')?.replace(/\/$/, '')
const TOKEN = cfg('MATRIX_ACCESS_TOKEN')

async function send(eventType: string, content: Json): Promise<string | undefined> {
  const txn = `hook-${Date.now()}-${Math.random().toString(36).slice(2)}`
  const url = `${HS}/_matrix/client/v3/rooms/${encodeURIComponent(ROOM!)}/send/${eventType}/${txn}`
  const res = await fetch(url, {
    method: 'PUT',
    headers: { Authorization: `Bearer ${TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify(content),
    signal: AbortSignal.timeout(8000),
  })
  if (!res.ok) throw new Error(`send ${eventType} failed: ${res.status} ${await res.text()}`)
  return (await res.json()).event_id
}

function notice(markdown: string, threadRoot?: string): Json {
  const body: Json = { msgtype: 'm.notice', body: markdown }
  const html = markdownToHtml(markdown)
  if (html) Object.assign(body, { format: 'org.matrix.custom.html', formatted_body: html })
  if (threadRoot) {
    body['m.relates_to'] = { rel_type: 'm.thread', event_id: threadRoot, is_falling_back: true, 'm.in_reply_to': { event_id: threadRoot } }
  }
  return body
}

const post = (md: string, root?: string) => send('m.room.message', notice(md, root))
const react = (eventId: string, key: string) =>
  send('m.reaction', { 'm.relates_to': { rel_type: 'm.annotation', event_id: eventId, key } })

// ── per-session state (one file per key, so parallel hooks never race on a shared file) ──

const normId = (id: string) => String(id).replace(/^agent-/, '')

function stateDir(session: string): string {
  const d = join(STATE_ROOT, session.replace(/[^\w.-]/g, '_'))
  mkdirSync(d, { recursive: true })
  return d
}
function readState(session: string, key: string): Json | null {
  try { return JSON.parse(readFileSync(join(stateDir(session), `${key}.json`), 'utf-8')) } catch { return null }
}
function writeState(session: string, key: string, v: Json): void {
  writeFileSync(join(stateDir(session), `${key}.json`), JSON.stringify(v))
}
function dropState(session: string, key: string): void {
  try { unlinkSync(join(stateDir(session), `${key}.json`)) } catch {}
}
function pruneStale(): void {
  try {
    for (const name of readdirSync(STATE_ROOT)) {
      const p = join(STATE_ROOT, name)
      if (Date.now() - statSync(p).mtimeMs > STALE_MS) rmSync(p, { recursive: true, force: true })
    }
  } catch {}
}

/** Append the correlation ids of each event to a small capped log, for debugging id mismatches. */
function logIds(input: Json): void {
  try {
    mkdirSync(STATE_ROOT, { recursive: true })
    const p = join(STATE_ROOT, 'events.log')
    if (existsSync(p) && statSync(p).size > 200_000) unlinkSync(p)
    const r = input.tool_response ?? {}
    const line = JSON.stringify({
      t: new Date().toISOString(), ev: input.hook_event_name, tool: input.tool_name, tool_use_id: input.tool_use_id,
      agent_id: input.agent_id, agent_type: input.agent_type, status: r.status, agentId: r.agentId,
    })
    writeFileSync(p, line + '\n', { flag: 'a' })
  } catch {}
}

// ── formatting ──

function fmtDuration(ms?: number): string | undefined {
  if (!ms && ms !== 0) return undefined
  const s = Math.round(ms / 1000)
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`
}
function fmtTokens(n?: number): string | undefined {
  if (!n) return undefined
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k tokens` : `${n} tokens`
}
function truncate(text: string): string {
  const t = text.trim()
  return t.length > MAX_REPORT ? `${t.slice(0, MAX_REPORT)}\n\n… *(truncated, ${t.length} chars total)*` : t
}
function footer(parts: (string | undefined)[]): string {
  return parts.filter(Boolean).join(' · ')
}

// ── handlers ──

async function onAgentPre(input: Json): Promise<void> {
  const ti = input.tool_input ?? {}
  const type = ti.subagent_type || 'general-purpose'
  const model = ti.model ? `\`${ti.model}\`` : '*default model*'
  const bg = ti.run_in_background ? ' · background' : ''
  const nested = input.agent_id ? ` · spawned by *${input.agent_type || 'subagent'}*` : ''
  const desc = String(ti.description || '').trim() || '(no description)'
  const root = await post(`🤖 **${type}** · ${model}${bg}${nested}\n\n${desc}`)
  if (root) writeState(input.session_id, `tool-${input.tool_use_id}`, { root, started: Date.now() })
}

async function onAgentPost(input: Json): Promise<void> {
  const key = `tool-${input.tool_use_id}`
  const st = readState(input.session_id, key)
  if (!st) return
  dropState(input.session_id, key)
  const r = input.tool_response ?? {}
  const model = r.resolvedModel ? `\`${r.resolvedModel}\`` : undefined
  if (r.status === 'async_launched') {
    if (r.agentId) writeState(input.session_id, `agent-${normId(r.agentId)}`, { ...st, model: r.resolvedModel })
    await post(`⏳ Running in background${model ? ` on ${model}` : ''}`, st.root)
    return
  }
  if (r.status === 'completed') {
    const text = Array.isArray(r.content)
      ? r.content.filter((c: Json) => c?.type === 'text').map((c: Json) => c.text).join('\n\n')
      : String(r.content ?? '')
    const used = Array.isArray(r.modelsUsed) && r.modelsUsed.length > 1 ? `models: ${r.modelsUsed.join(', ')}` : undefined
    const meta = footer([model, used, fmtTokens(r.totalTokens), fmtDuration(r.totalDurationMs ?? input.duration_ms),
      r.totalToolUseCount != null ? `${r.totalToolUseCount} tool calls` : undefined])
    await post(`${truncate(text) || '*(no report)*'}\n\n---\n✅ ${meta || 'done'}`, st.root)
    await react(st.root, '✅')
    return
  }
  await post(`⚠️ Subagent ended with status \`${r.status ?? 'unknown'}\``, st.root)
  await react(st.root, '⚠️')
}

async function onHandback(input: Json): Promise<void> {
  if (!input.agent_id) return
  const key = `agent-${normId(input.agent_id)}`
  const st = readState(input.session_id, key)
  const msg = input.tool_input?.message
  if (st && typeof msg === 'string') writeState(input.session_id, key, { ...st, report: msg })
}

async function onSubagentStop(input: Json): Promise<void> {
  if (!input.agent_type || !input.agent_id) return // internal agents (prompt suggestions etc.)
  const key = `agent-${normId(input.agent_id)}`
  const st = readState(input.session_id, key)
  if (!st) return // foreground agents are reported by PostToolUse
  dropState(input.session_id, key)
  const text = st.report || input.last_assistant_message || ''
  const meta = footer([st.model ? `\`${st.model}\`` : undefined, fmtDuration(Date.now() - st.started)])
  await post(`${truncate(text) || '*(no report)*'}\n\n---\n✅ ${meta || 'done'}`, st.root)
  await react(st.root, '✅')
}

async function main(): Promise<void> {
  if (!ROOM || !HS || !TOKEN) return
  const input: Json = JSON.parse(await Bun.stdin.text())
  if (!input.session_id) return
  pruneStale()
  logIds(input)
  const ev = input.hook_event_name
  const tool = input.tool_name
  if (ev === 'PreToolUse' && (tool === 'Agent' || tool === 'Task')) return onAgentPre(input)
  if (ev === 'PreToolUse' && tool === 'SubagentHandback') return onHandback(input)
  if (ev === 'PostToolUse' && (tool === 'Agent' || tool === 'Task')) return onAgentPost(input)
  if (ev === 'SubagentStop') return onSubagentStop(input)
}

try {
  await main()
} catch (err) {
  console.error('matrix subagent hook:', err instanceof Error ? err.message : err)
}
process.exit(0)
