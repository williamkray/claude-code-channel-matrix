> **This project has moved.** Its home is now <https://git.mssj.me/wreck/claude-code-channel-matrix>. This GitHub repository is a mirror of that one; please go there for the latest code and releases.

# claude-code-channel-matrix

A [Claude Code channel plugin](https://code.claude.com/docs/en/channels-reference) that connects Claude to Matrix rooms. Messages from allowed Matrix users are forwarded to Claude, and Claude can reply and react directly in Matrix.

> This is a fork of [zekker6/claude-code-channel-matrix](https://github.com/zekker6/claude-code-channel-matrix). It adds automatic Markdown rendering, read receipts, [subagent threads](#subagent-threads), exiting when the parent Claude session goes away, and a [room-per-project launcher](#launcher-one-room-per-project-binclaude-matrix) with Matrix space support. Upstream changes are merged from `upstream/master` into `main`.

## How it works

The plugin runs an MCP server that maintains a long-polling sync loop against the Matrix Client-Server API. On each sync cycle it:

- Forwards incoming text, image, file, audio and video messages from allowed senders to Claude as channel notifications
- Auto-joins rooms when invited by an allowed user
- Marks forwarded messages as read (read receipt + fully-read marker) so you can see Claude picked them up
- Optionally reacts to forwarded messages with a configurable acknowledgment emoji
- Supports per-project threading — each Claude Code session gets its own thread in a room
- Relays Claude Code's tool permission prompts to Matrix so you can approve or deny remotely with a reaction
- Shows a "typing" indicator in the room while Claude works on a message, so longer turns visibly signal progress
- Renders Claude's Markdown replies as formatted HTML
- Mirrors subagent activity into Matrix threads via plugin hooks (what ran, which model, and the result)

Claude receives messages tagged with room ID, room name, sender, and event ID, and can use these tools:

- **reply** — send a message to a Matrix room. Markdown in `text` is rendered to HTML automatically; an explicit `html` argument overrides it. `files` attaches local files
- **react** — react to a specific message with an emoji
- **fetch_messages** — read earlier messages in the room ([history](#files-and-history))
- **download_attachment** — download a message's attachment again

`reply` and `react` return a `matrix.to` permalink to the event (the sent message, or the message reacted to). The MCP instructions tell Claude to end a channel-driven turn with just that link in the terminal instead of repeating the reply, which avoids paying for the same answer twice and lets you click through to the message from your terminal.

## Prerequisites

You need a Matrix bot account with an access token. To create one:

1. Register a new account on your Matrix homeserver (e.g. via Element or `curl`)
2. Obtain an access token
3. Note down the bot's full user ID (e.g. `@claude-bot:example.com`)

## Installation

Add the marketplace and install the plugin from within Claude Code:

```
/plugin marketplace add williamkray/claude-code-channel-matrix
/plugin install matrix@claude-code-channel-matrix
```

Channel plugins that are not on the official approved allowlist require the `--dangerously-load-development-channels` flag to run:

```bash
claude --dangerously-load-development-channels plugin:matrix@claude-code-channel-matrix
```

> To use the original upstream plugin instead, add `zekker6/claude-code-channel-matrix` as the marketplace.

## Launcher: one room per project (`bin/claude-matrix`)

`bin/claude-matrix` is a small Python launcher, standard library only. It starts Claude Code with this plugin bound to a dedicated Matrix room for the current project, so the plugin doesn't have to be installed at user scope. Installing it there would make it start in every session and sync every room.

```bash
alias claude-matrix=~/Code/claude-code-channel-matrix/bin/claude-matrix   # e.g. in ~/.bashrc

claude-matrix                     # use (or create) this project's room
claude-matrix --room '#ops:example.com'   # adopt an existing unencrypted room for this project
claude-matrix --new-room          # create a fresh room, replacing the mapping
claude-matrix --list              # show project -> room mappings
claude-matrix --worktree --tmux   # anything else is passed through to `claude`
```

- **Project:** the git toplevel of the current directory, or the directory itself outside a repo. Mappings are stored in `~/.claude/channels/matrix/rooms.json`.
- **New rooms:** room version 12, private, unencrypted (the plugin doesn't support E2EE). Every user in `access.json` `allowedUsers` is invited and listed in `additional_creators`, so they have full control alongside the bot. Owners who have left are re-invited on launch.
- **Launch:** runs `claude --plugin-dir <repo>/plugins/matrix-channel --dangerously-load-development-channels plugin:matrix@inline` with `MATRIX_ROOM_IDS` set to the project's room. Set `CLAUDE_MATRIX_PLUGIN_DIR` to use a different plugin directory.
- **Credentials:** read from the same `~/.claude/channels/matrix/.env` the plugin uses.

### Spawning sessions in tmux (`claude-matrix spawn`)

```bash
claude-matrix spawn ~/Code/myproject --prompt "Look at the open issues and propose a plan"
claude-matrix spawn ~/Code/newthing --create   # mkdir + git init first
```

`spawn` starts a `claude-matrix` session for a directory in a new detached tmux window named after the project. It uses `--tmux-session`, then `$CLAUDE_MATRIX_TMUX_SESSION`, then the current tmux session, then the first existing one, and creates a `claude` session if there are none. It accepts the development-channels warning automatically. It also answers the first-run workspace trust prompt ("Yes, I trust this folder") when the folder's git root is under `spawn_roots` (default `~/Code`). Trusting a folder lets its project settings, hooks and MCP servers run, so it leaves the prompt for a human, and says why on stderr, when the folder is outside those roots, has executable config (`.mcp.json`, `.claude/hooks`, hooks/MCP/env keys in `.claude/settings*.json`, risky `core.*` git settings), has a `.git` file (worktree/submodule), or shows anything other than the plain two-option prompt. Set `"auto_trust": false` in `daemon-settings.json` to turn it off. Only fresh spawns do this: `restart`, `up` and auto-recover never answer a trust prompt, since one appearing on a resumed session means trust was revoked. `--prompt` becomes the new session's opening message. `spawn` exits non-zero if the new session does not become ready within 60 s (the window is left in place; the last screen lines are printed); waiting on the workspace trust prompt is not a failure. The launcher puts a `cd ... && claude-matrix ...; exec "$SHELL"` line in the new window, so a POSIX-compatible default shell (bash, zsh, sh) is required in tmux. `spawn` refuses to start a second session for a project that already has one running unless you pass `--force`. Anything after `--` is passed through to `claude`.

Sessions started by the launcher get `CLAUDE_MATRIX_LAUNCHER` in their environment, and the plugin ships a `spawn` skill. Ask any session (for example from Matrix) to "spin up a session for X", and it picks the directory, runs `spawn` with your request as the opening prompt, and reports the window and room back to you.

### Managing sessions

Every session started with `spawn` is recorded in `~/.claude/channels/matrix/registry.json` (project, tmux session, extra `claude` args), so the launcher knows which sessions *should* exist. Sessions you started by hand are shown by `status` with a `*`, and `restart-all` adopts them into the registry.

```bash
claude-matrix status                 # state, project, model, uptime, turn time, tmux window and room
claude-matrix model vaycay opus      # save --model for a session and restart it (default removes it)
claude-matrix model --all haiku      # ...for every non-paused session
claude-matrix restart vaycay --model opus
claude-matrix clear vaycay           # restart with a FRESH conversation (no --continue)
claude-matrix tail vaycay 60         # last 60 lines of its screen (default 40, max 200)
claude-matrix logs [daemon|restart|vaycay]   # daemon journal, restart log, or a session's screen
claude-matrix send vaycay /compact keep the api notes   # slash command into an IDLE session
claude-matrix pause vaycay           # exclude from bare up, restart-all, model --all
claude-matrix resume vaycay          # undo pause and clear the attention flag
claude-matrix up vaycay              # start one registered session (even if paused)
claude-matrix stop vaycay            # /exit an idle session and unregister it
claude-matrix restart vaycay --wait  # restart one session (e.g. to pick up a new default model)
claude-matrix restart-all            # restart everything
claude-matrix restart-all -- --model opus   # ...with new claude args (saved to the registry)
claude-matrix up                     # start registered sessions that are down (boot recovery; exits 1 if any start failed)
```

`<dir|name>` is either a path or the basename of a registered, running or known project. Ambiguous names are rejected with the candidates listed. States are `idle`, `busy` (mid-turn, or background agents running), `blocked` (a dialog or permission prompt is showing), `draft` (text in the input box), `unknown`, `running (no tmux)` and `down`. A session counts as idle only if its input box is positively found and empty (a greyed suggestion is fine), so nothing is ever typed into a dialog or over a draft. Background agents count as busy even after the main turn has ended: anything under the input box that looks like a task row (a `◯`/`○`/`◌`/`◉`/`⏺`/`●` line other than the `● main` header, an `<n>s/m/h ... ↓ <n>k tokens` stats line, `Running`, or the `↓ to manage` hint) is treated as busy, and so is a live spinner line (`✻ Verb… (27s ...`) within 25 lines above the input box even when the footer hint is hidden, so `restart`/`stop`/`clear`/`send` never `/exit` a session whose agent is still working. When in doubt the classifier says busy; a false busy only delays a restart.

- **`stop`/`restart`** type `/exit` into idle sessions only and never kill anything; Enter is pressed only after the input box is re-read and holds exactly `/exit` (if a turn started meanwhile the text is cleared and the session is reported busy). Busy or blocked sessions are skipped, or with `--wait` polled every 5 seconds for up to 30 minutes until idle.
- **`--continue`:** restarts and `up` start `claude --continue`, which resumes the most recent conversation in that directory. A directory with no earlier conversation starts fresh.
- **Background runs:** `restart` and `restart-all` re-exec themselves detached (log: `~/.claude/channels/matrix/restart.log`) when run from inside a claude session or with `--detach`, so a tool timeout can't interrupt them half way. Once a session has exited it is always respawned, and SIGTERM/SIGHUP are deferred until that respawn finishes. A global lock serializes exits and spawns.
- **Registered args:** only your extra `claude` args are saved; `--continue`, `--resume`, `--new-room`, `--list` and the prompt are dropped. `-- ` with nothing after it clears them. Adopted sessions have their args read from `/proc`.
- **`model` / `--model`:** the model must be an alias (`sonnet`, `opus`, `haiku`, `opusplan`, optionally with `[1m]`), a `claude-...` id, or `default` (removes the saved `--model`). It is saved in the registry before the restart; a busy session reports `skipped: busy; model X saved, applies at next restart`. `--model` cannot be combined with `-- claude args`.
- **`clear` vs `send /clear`:** `clear` starts a new process with a fresh conversation (the old one stays resumable with `claude --resume`; it reloads CLAUDE.md, config and model, about 15 s). `send <name> /clear` clears inside the same process and is faster.
- **`send`** only accepts `/clear`, `/cost`, `/context` and `/compact [args]` (single line, max 200 chars), only into an idle session, only while no other lifecycle operation is running, and presses Enter only after verifying the text landed in the empty input box (otherwise it clears the box and reports); after Enter it re-checks that the box emptied (a slash menu that only autocompleted is cleared and reported as `typed but not submitted`). It waits up to 2 s for the lifecycle lock. Plain text is refused.
- **`pause`/`resume`:** paused sessions are skipped by bare `up`, `restart-all` and `model --all` (they print `paused (skipped)`); explicit `up X`, `restart X`, `clear X` and `model X M` still work. Sessions flagged `attention` are skipped by bare `up` as well. `status` shows `[paused]` and `[attn]`.
- **`status` columns:** `MODEL` is the running model, or `running→saved` when the registry differs; `TURN` is how long a busy session has been busy, read from the daemon's `watch.json` (`?` when the daemon hasn't written it recently).
- **`tail`/`logs`** scrub `access_token` (also JSON-quoted), `Bearer ...`, `syt_...` and `sk-ant-...` strings and the literal `MATRIX_ACCESS_TOKEN` value on a best-effort basis; a pane can still show other secrets, so keep the control room private.
- **Isolation env vars (dev/test harness only):** `CLAUDE_MATRIX_TMUX_SOCKET` (use `tmux -L <name>`), `CLAUDE_MATRIX_SCOPE_TMUX_SESSION` + `CLAUDE_MATRIX_SCOPE_ROOT` (only see sessions in that tmux session whose project is under the root), `CLAUDE_MATRIX_TMUX_LOG` (append every tmux command), `CLAUDE_MATRIX_DAEMON_LOG` (file for `logs daemon`). Scope mode refuses to run without a non-default socket, the scope session and a state dir under the root, never targets projects outside the root, and refuses `install-service`.
- **Self-restart:** if the session running the command is one of the targets, it is handled last and asynchronously. A detached helper waits for the session's current turn to finish, then restarts it, logging to `~/.claude/channels/matrix/restart-self.log`.

### Control daemon

`claude-matrix daemon` is an always-on process that listens in a "Claude control" room for commands. The room is created on first run (same settings as project rooms, linked into the space if one is set) and saved in `control.json`. Only users in `access.json` `allowedUsers` are obeyed.

| Command | Does |
|---|---|
| `!status` | list sessions (state, model, uptime, turn time) |
| `!spawn <dir\|name> [--create] [prompt...]` | start a session for a known project name, or a path under `spawn_roots` (default `~/Code`); `--create` makes the directory first, e.g. `!spawn ~/Code/foo --create` |
| `!restart <name> [--wait] [--model M]` | restart one session |
| `!restart-all [--wait] [--model M]` | restart every session (paused skipped) |
| `!model <name\|all> <model> [--wait]` | set model and restart |
| `!clear <name> [--wait]` | restart with a fresh conversation |
| `!send <name> /clear\|/cost\|/context\|/compact [args]` | type a slash command into an idle session |
| `!tail <name> [n]` | last n lines of a session's screen |
| `!logs [daemon\|restart\|<name>]` | daemon journal, restart log or a pane |
| `!pause <name>` / `!resume <name>` | exclude / re-include a session |
| `!stop <name>` | exit and unregister a session |
| `!up [name]` | start registered sessions that are down (paused/attention skipped) |
| `!help` | list commands |

Commands run the launcher itself as a subprocess and the output comes back as a notice. History is not replayed, so commands sent while the daemon was down are ignored (this avoids re-running a stale `!restart-all`). On start the daemon runs `up` and posts to the control room if it started or failed to start anything. It never touches a *running* session on its own; it can restart a registered session that has *crashed*, but only if you opt in (see [Auto-recover and alerts](#auto-recover-and-alerts)).

To run it at boot:

```bash
claude-matrix install-service   # writes ~/.config/systemd/user/claude-matrix.service, enables and starts it
journalctl --user -u claude-matrix -f
loginctl enable-linger $USER    # needed to start at boot without logging in
```

The unit uses `KillMode=process`, so stopping or restarting the daemon doesn't kill the tmux server that holds your sessions. A tmux server started by the service (for example by `up` after a reboot) has the service's environment: `PATH` is frozen at install time and there is no SSH agent. Rerun `install-service` after changing your `PATH`.

Lifecycle commands (`!spawn`, `!restart`, `!restart-all`, `!model`, `!clear`, `!stop`, `!up`) run one at a time in a worker with no timeout, so `!status`, `!help`, `!tail`, `!logs`, `!pause`, `!resume` and `!send` (which runs inline and refuses if a lifecycle operation holds the lock) stay responsive. A queued command that waited more than 120 s behind another operation is refused with an `expired` notice instead of running late. Every target must be a bare project name (known projects only). The one exception is `!spawn`, which also takes a path, but only a known project or a directory strictly under one of the allowed roots (see `spawn_roots` below); anything else is refused, with or without `--create`. Only one daemon runs per state dir (`daemon.lock`).

#### Auto-recover and alerts

A watcher thread in the daemon checks every registered session once a minute (`CLAUDE_MATRIX_WATCH_INTERVAL`, seconds, default 60). It starts only after the first successful Matrix sync and after the daemon's start-up `up` has finished, so it never races boot recovery. It posts to the control room as plain `m.notice` lines (no code block); everything that happens in one tick is combined into one message, and a message that could not be delivered is kept and re-posted when the connection is back.

**Auto-recover is OFF by default.** Switch it on (and off again, live, no restart needed) in `~/.claude/channels/matrix/daemon-settings.json`:

```json
{"auto_recover": true, "busy_alert_minutes": 45}
```

`auto_recover` must be exactly `true`. The kill switch fails closed: whenever the file cannot be read or parsed (at daemon start or while running) `auto_recover` is forced off for that read (one line is logged) and `busy_alert_minutes` keeps its last good value; the next valid read applies the file again, so fixing a typo resumes recovery without a restart. `busy_alert_minutes` is a number, default 45, `0` disables the alert.

`spawn_roots` (optional) is a list of absolute directories (`~` is expanded, symlinks resolved, invalid entries ignored; default `["~/Code"]`). A chat `!spawn <path>` is only accepted for a known project or a path strictly under one of these roots, for existing directories and for `--create` alike. `claude-matrix spawn` from a terminal is unrestricted.

```json
{"auto_recover": true, "spawn_roots": ["~/Code", "/srv/projects"]}
```

*What counts as a crash.* Every session window is started through a small wrapper that records claude's exit status in `exit/<hash of project path>` in the state dir (and marks the tmux window with `@claude-matrix-exitfile`); every start (the wrapper window and a hand start alike) removes the file, and a file older than the project's running process is ignored, so a stale crash code can never resurrect a session you closed on purpose. The watcher acts on that status:

| Exit status | Meaning | The daemon |
|---|---|---|
| any non-zero except 129/130 (e.g. 137 `kill -9`/OOM, 143 SIGTERM, 1 crash) | crash | restarts it with `--continue` (only if `auto_recover` is on) and posts `a crashed (exit 137); auto-recovered` |
| 0, 129 (SIGHUP), 130 (Ctrl-C) | you closed it (`/exit`, terminal, Ctrl-C) | one notice, no restart. Note that the next daemon restart's start-up `up` (and a bare `!up`) would start it again unless you `!pause` or `!stop` it |
| no exit file (window killed, tmux server died, window started before the wrapper existed, or started by hand) | unknown | one `a is down (exit unknown); !up a` notice, never a restart. Boot and tmux-server loss remain the job of the start-up `up`. `restart-all` refreshes old windows so they record exit codes |

A fatal error that makes claude exit with status 0 is therefore not recovered. A session must be down on two consecutive ticks (60-120 s) before anything is done, so a restart you are running yourself is never mistaken for a crash, and the watcher skips its decisions on any tick where a lifecycle operation (`!restart`, `!stop`, `!up`, ...) holds the lifecycle lock.

*Limits.* At most 3 automatic recoveries per session per rolling hour (the attempts are stored with wall-clock times in `watch.json`, so a daemon restart does not reset them). The 4th crash is not recovered: the daemon posts one `giving up on a (crash loop...)` notice and sets the `attention` flag on the session (shown as `[attn]` in `!status`). A flagged session is skipped by the watcher, by bare `!up` and by the daemon's start-up `up`, so a restart-looping daemon cannot bypass the limit. The flag is cleared by explicitly starting the session (`!up a`, `!restart a`, `!clear a`, `!spawn`, bulk operations) or by `!resume a`. A failed recovery posts `auto-recover of a failed (2/3): <reason>`; a recovery that reports a timeout counts as a failure unless claude is in fact running. Paused sessions and flagged sessions are never recovered. Nothing is recovered while the daemon's Matrix sync is unhealthy (no sync for `30 + 2 x interval` seconds): no attempt is counted then, and notices queue up.

*Circuit breaker.* If crashes needing recovery are seen in 3 different sessions within 10 minutes (an OOM kill, a bad update), recovery stops for all sessions, one `recovery paused: 3 sessions went down within 10 min (...); use !up` notice is posted, and it re-opens after 30 minutes, or as soon as every such session is up again (`!up`).

*Busy alert.* A session that stays busy for longer than `busy_alert_minutes` triggers one `a busy for 47m00s (!tail a)` notice per turn; it re-arms when the session goes idle. Sessions in copy-mode never alert. The same busy start times feed the TURN column of `status`/`!status`.

*`watch.json`* in the state dir is written only by the daemon (every tick, atomically): `updated`, `busy_since`, `attempts`, `notified_exit` (which exit events were already announced, so a restart does not repeat them) and `breaker_until`. The CLI only reads it (`status`, TURN column). The `attention` and `paused` flags live in `registry.json`.

### Spaces

Set `MATRIX_SPACE_ID` (a room ID or `#alias`) in `.env` to keep project rooms in a Matrix space:

```
MATRIX_SPACE_ID=!yourspace:example.com
```

New rooms are created with an `m.space.parent` event pointing at the space. On every launch, the project's room is also added to the space (`m.space.child`) if it isn't there already, so existing rooms get adopted too. The bot must be a member of the space with power to send `m.space.child`. The simplest way to get that is to have the bot create the space with your user in `additional_creators`. If linking fails, the launcher prints a warning and starts anyway.

### Avatars

Ready-made images you can reuse for your own bot and space. They are plain `mxc://` URIs on the author's homeserver, so any homeserver can fetch them over federation (the media repo requires an authenticated client or a federating server; they are not hotlinkable from a browser).

| What | `mxc://` URI |
|---|---|
| Bot avatar | `mxc://mssj.me/eb6efd9b282b102a83a582be27ae7e383dc3d10d2132935233236893696` |
| Space avatar (512×512 WebP) | `mxc://mssj.me/cbf84f32ef78c802e447e1185c75422e3c08b61a2132936418299740160` |

Apply them with the bot's access token (the bot's user id and space id come from your `.env`):

```bash
# Bot profile picture
curl -X PUT -H "Authorization: Bearer $MATRIX_ACCESS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"avatar_url":"mxc://mssj.me/eb6efd9b282b102a83a582be27ae7e383dc3d10d2132935233236893696"}' \
  "$MATRIX_HOMESERVER_URL/_matrix/client/v3/profile/$(python3 -c 'import urllib.parse,os;print(urllib.parse.quote(os.environ["MATRIX_BOT_USER_ID"],safe=""))')/avatar_url"

# Space picture (the bot needs power to send m.room.avatar)
curl -X PUT -H "Authorization: Bearer $MATRIX_ACCESS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"url":"mxc://mssj.me/cbf84f32ef78c802e447e1185c75422e3c08b61a2132936418299740160","info":{"mimetype":"image/webp","w":512,"h":512}}' \
  "$MATRIX_HOMESERVER_URL/_matrix/client/v3/rooms/$(python3 -c 'import urllib.parse,os;print(urllib.parse.quote(os.environ["MATRIX_SPACE_ID"],safe=""))')/state/m.room.avatar"
```

If the author's server is ever unreachable the URIs stop resolving; download the images and upload them to your own server for anything long-lived.

## Configuration

Run the configure slash command inside Claude Code:

```
/matrix:configure <homeserver_url> <access_token>
```

You will be prompted for the bot's Matrix user ID. This writes credentials to `~/.claude/channels/matrix/.env`:

```
MATRIX_HOMESERVER_URL=https://matrix.example.com
MATRIX_ACCESS_TOKEN=syt_...
MATRIX_BOT_USER_ID=@claude-bot:example.com
```

Alternatively, set these environment variables directly or create the `.env` file manually.

## Access control

Only messages from explicitly allowed Matrix users are forwarded to Claude. Manage the allowlist with:

```
/matrix:access add @alice:example.com
/matrix:access remove @alice:example.com
/matrix:access list
```

The allowlist is stored at `~/.claude/channels/matrix/access.json`:

```json
{
  "allowedUsers": ["@alice:example.com"]
}
```

Every forwarded message gets a read receipt automatically. To also have the bot react to each forwarded message, set `ackReaction` to an emoji string (e.g. `"ackReaction": "👀"`). It is off by default.

## Per-project threading

When threading is enabled, each Claude Code session creates its own thread in the designated anchor room. This keeps conversations organized — replies from different projects don't mix in the room timeline.

**Thread mode and room mode are mutually exclusive.** Use `MATRIX_ROOM_IDS` for multi-room listening without threads, or `MATRIX_THREAD_ROOT_ROOM_ID` for single-room threading.

### Enabling threads

Add to your `.env` file or set as environment variables:

```
MATRIX_THREADS=true
MATRIX_THREAD_ROOT_ROOM_ID=!your-room-id:example.com
```

The project name defaults to the basename of Claude Code's working directory. To override it:

```
MATRIX_THREADS=true
MATRIX_THREAD_ROOT_ROOM_ID=!your-room-id:example.com
MATRIX_THREAD_PROJECT=my-project
```

### How it works

1. On startup, the plugin creates a thread root message ("Thread: my-project") in the anchor room
2. In Element (or any thread-aware client), you see the thread and reply within it
3. Claude receives threaded messages and replies inside the thread
4. Non-threaded messages are always ignored when threading is enabled — use the thread

Thread roots are persisted in `~/.claude/channels/matrix/threads.json`, so the same thread is reused across sessions for the same project.

### Multiple projects

If you run Claude Code sessions in different project directories simultaneously, each session creates its own thread in the anchor room. Messages in a project's thread are only forwarded to that project's session.

> **Breaking change:** Previous versions allowed `MATRIX_ROOM_IDS` alongside `MATRIX_THREADS=true`. This is no longer valid — use `MATRIX_THREAD_ROOT_ROOM_ID` instead.

## Permission relay

When Claude Code needs approval for a tool use (Bash, Write, Edit, etc.) the local terminal dialog opens and the session pauses. With permission relay, the same prompt is mirrored to Matrix as a message you can approve from your phone or any client.

No configuration is required - the relay is on as soon as Claude Code v2.1.81+ sees the plugin's `claude/channel/permission` capability.

### How it works

1. Claude Code sends the plugin a permission request (tool name, description, arguments preview, plus a short request ID).
2. The plugin posts a prompt message to Matrix and pre-reacts with ✅ and ❌.
3. Any allowlisted user reacts ✅ to allow or ❌ to deny. The first verdict wins.
4. The local terminal dialog stays live in parallel - whichever side answers first decides; the other is dropped.

The prompt is posted to:

- The configured thread when threading is enabled (`MATRIX_THREAD_ROOT_ROOM_ID`)
- Otherwise, the room of the most recent forwarded message
- Otherwise, the first entry in `MATRIX_ROOM_IDS` (if set)

If none of these are available, the request is dropped with a log line - send a message first so the plugin knows where to route the prompt.

### Security

Only reactions from senders in [the allowlist](#access-control) count. The plugin's own reactions are ignored. Reactions outside ✅/❌ are silently dropped, as are reactions on messages that aren't tied to an active permission request.

Stale prompts (no reaction within one hour) are forgotten, so a late reaction cannot resurrect them.

## Typing indicator

When a message is forwarded to Claude, the bot starts a Matrix typing notification in that room and keeps it alive until Claude replies. This gives you the standard "Claude is typing..." cue in Element (or any Matrix client) for the whole duration of a turn, so long-running tasks no longer look idle while Claude reads files, runs commands, and thinks.

The indicator clears as soon as Claude's reply is sent, and also on a failed reply attempt so it can never get stuck on. A plugin `Stop` hook also clears it when Claude's turn ends, so a turn that finishes with only a reaction, or with no Matrix output at all, doesn't leave the bot "typing". (The hook finds its session's server through `~/.claude/channels/matrix/sessions/<claude pid>.pid` and signals it with `SIGUSR2`.) As a backstop, each working session's lease expires after 10 minutes, and Matrix expires the notification automatically after 30 seconds without a refresh.

When multiple Claude Code sessions share a room (several mux clients, or multiple projects threaded into one anchor room), typing is reference-counted across them by the multiplexer owner. The indicator turns on when the first session starts working and turns off only when the last one finishes, so one session replying never clears another session's still-running turn.

No configuration is required and the behavior is always on.

> **Scope:** this surfaces *that* Claude is working, not *what* it is doing. The channel protocol does not expose tool calls or reasoning to the plugin. Subagent activity is surfaced separately through [subagent threads](#subagent-threads).

## Markdown formatting

Claude writes Markdown, so the `reply` tool renders `text` to `org.matrix.custom.html` with Bun's built-in Markdown renderer (`Bun.markdown`). It covers bold/italic, inline and fenced code, lists, blockquotes, tables, strikethrough, and autolinks. The raw Markdown is kept as the plain-text `body` for clients that don't render HTML.

- Raw HTML in the text is escaped rather than passed through, so text like `List<String>` shows up as written.
- Single line breaks inside a paragraph become `<br>`, as chat users expect.
- Messages with no formatting are sent as plain text with no `formatted_body`.
- If the caller passes `html`, it is used as-is instead.

## Read receipts

When a message from an allowed sender is forwarded to Claude, the bot posts to `/rooms/{roomId}/read_markers`. That sets both the public `m.read` receipt and the `m.fully_read` marker on the event. You see the bot's read marker move as soon as Claude has the message, so no acknowledgment emoji is needed.

## Catch-up on startup

Messages sent to a room while no session is running for it aren't lost. When a session starts, the plugin looks up the bot's read marker in each of its rooms (the plugin marks every forwarded message read) and forwards anything after it (or, in a room where it has never delivered a message, the most recent messages): at most the 20 newest messages from the last 24 hours. Catch-up only runs when `MATRIX_ROOM_IDS` is set, as it is with the launcher, so an "all rooms" session never replays history. A message delivered by both catch-up and the live sync is forwarded only once.

## Subagent threads

The plugin ships Claude Code [hooks](https://code.claude.com/docs/en/hooks) (`hooks/hooks.json` and `hooks/subagent.ts`). They post each subagent Claude spawns as a thread in the session's room. The threads are for display only, so you can see work happening; replies in them are not routed to the subagent.

- **Start** (`PreToolUse` on `Agent`): a thread root such as "🤖 **Explore** · `haiku`" with the task description. It shows the requested model, or *default model* if none was requested. Agents spawned by another subagent are labelled as such.
- **Foreground finish** (`PostToolUse`, status `completed`): a one-line "✅" summary is posted in the thread: the model it actually ran on, tokens, duration, and tool-call count. The root gets a ✅ reaction.
- **Background agents** (`PostToolUse`, status `async_launched`): "⏳ Running in background on `<model>`" is posted at launch. On `SubagentStop`, a "✅" line with the model and duration is posted and the root gets ✅.

The agent's report itself isn't mirrored. The main session summarizes it in its own reply, so posting it in the thread would only duplicate that.

The hooks are active only when `MATRIX_ROOM_IDS` is set, and they post to the first room listed. They read credentials from the same `.env` file. They never block or fail a tool call: errors are logged to stderr and the hook exits 0. They cost no model tokens. Per-agent state is kept as one file per agent under `$CLAUDE_PLUGIN_DATA/subagent-threads/`, and stale entries are pruned after a day. A small `events.log` there records hook correlation IDs for debugging.

Thread mode (`MATRIX_THREAD_ROOT_ROOM_ID`) is not supported, because Matrix threads can't be nested.

## Optional configuration

### Room filtering

Restrict the plugin to specific rooms:

```
MATRIX_ROOM_IDS=!room1:example.com,!room2:example.com
```

When not set, the plugin listens to all rooms the bot has joined.

### Image size limit

Set the maximum image download size (default 10MB):

```
MATRIX_MAX_IMAGE_SIZE=5242880
```

Or in `access.json`:

```json
{
  "allowedUsers": ["@alice:example.com"],
  "maxImageSize": 5242880
}
```

## Files and history

- **Receiving:** files, audio and video from allowed users are saved under `/tmp/claude-matrix-images` and Claude gets the path. They are deleted after an hour, or when the session ends; `download_attachment` fetches one again.
- **Sending:** `reply` takes up to 10 `files`. They must be regular files inside the session's working directory (symlinks are resolved). Refused: a working directory that is your home directory or `/`, hidden files and anything in a hidden directory (`.git`, `.env*`, `.ssh`, `.aws`, ...), names that look like credentials (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `credentials*`, `*secret*`, `*token*`, ...), hardlinked files, and the channel's own state. All paths are checked before anything is sent.
- **History:** `fetch_messages` returns up to 50 messages at a time, with a token for older ones. In thread mode it reads this session's thread only. Messages from anyone not on the allowlist are left out.
- **Scope:** `fetch_messages` and `reply` with `files` require `MATRIX_ROOM_IDS` (or thread mode), and refuse otherwise, so a session cannot read or send files to every room the bot has joined. `claude-matrix` always sets it. They work only in the configured rooms. Text-only replies are unaffected.
- **Notifications:** replies are sent as `m.notice`, which the default Matrix push rules never notify for. Set `MATRIX_NOTIFY_REPLIES=true` (or `1`) to send them as `m.text` instead, so your phone buzzes. The trade-off: the control daemon runs `m.text` messages as commands, so `m.text` replies can be parsed as commands and can start bot loops. Do not enable it in a room the control daemon watches (the control room or any room it serves); use it only for rooms where a session is the sole bot.
- **Size limit:** 50MB each way. Change it with `MATRIX_MAX_FILE_SIZE` (bytes). Images received keep their own [limit](#image-size-limit). Your homeserver may have a lower upload limit.

## macOS

The plugin and plain `claude-matrix` (one room per project) work on macOS. The session management commands (`spawn`, `status`, `restart`, `daemon`, ...) read `/proc` and are refused there.

To keep state apart from another Matrix plugin that uses `~/.claude/channels/matrix`, set `MATRIX_CHANNELS_DIR` before starting `claude-matrix`.

## Process lifecycle

The plugin server exits when its parent Claude Code session goes away, either when stdin closes or when it is reparented, which a 5-second watchdog checks. Without this, a session that exits without signalling its MCP server would leave an orphaned multiplexer owner. That process holds `mux.lock` and silently stalls message delivery to every newer session. When the owner exits, a remaining client takes over and resumes from the saved sync token, so no messages are lost.

## Development

The `bin/claude-matrix` launcher has a stdlib unit-test suite (no dependencies, no real tmux or state dir):

```bash
task test:py   # PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -t .
```

`dev/harness.sh` runs the launcher and daemon against an isolated tmux server, state dir and fake `claude` for end-to-end checks.

Run the plugin tests from the plugin directory:

```bash
cd plugins/matrix-channel
bun test
```

If you run the tests from inside a channel session, unset the room variables first (`env -u MATRIX_ROOM_IDS bun test`). Otherwise the inherited environment breaks the `loadConfig` tests.

For local testing without the marketplace, use `--plugin-dir`:

```bash
claude --plugin-dir ./plugins/matrix-channel --dangerously-load-development-channels plugin:matrix@inline
```

## License

[MIT](LICENSE)
