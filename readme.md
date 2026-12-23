# claude-code-channel-matrix

A [Claude Code channel plugin](https://code.claude.com/docs/en/channels-reference) that connects Claude to Matrix rooms. Messages from allowed Matrix users are forwarded to Claude, and Claude can reply and react directly in Matrix.

> This is a fork of [zekker6/claude-code-channel-matrix](https://github.com/zekker6/claude-code-channel-matrix). It adds automatic Markdown rendering, read receipts, [subagent threads](#subagent-threads), exiting when the parent Claude session goes away, and a [room-per-project launcher](#launcher-one-room-per-project-binclaude-matrix) with Matrix space support. Upstream changes are merged from `upstream/master` into `main`.

## How it works

The plugin runs an MCP server that maintains a long-polling sync loop against the Matrix Client-Server API. On each sync cycle it:

- Forwards incoming `m.text` and `m.image` messages from allowed senders to Claude as channel notifications
- Auto-joins rooms when invited by an allowed user
- Marks forwarded messages as read (read receipt + fully-read marker) so you can see Claude picked them up
- Optionally reacts to forwarded messages with a configurable acknowledgment emoji
- Supports per-project threading — each Claude Code session gets its own thread in a room
- Relays Claude Code's tool permission prompts to Matrix so you can approve or deny remotely with a reaction
- Shows a "typing" indicator in the room while Claude works on a message, so longer turns visibly signal progress
- Renders Claude's Markdown replies as formatted HTML
- Mirrors subagent activity into Matrix threads via plugin hooks (what ran, which model, and the result)

Claude receives messages tagged with room ID, room name, sender, and event ID, and can respond using two tools:

- **reply** — send a message to a Matrix room. Markdown in `text` is rendered to HTML automatically; an explicit `html` argument overrides it
- **react** — react to a specific message with an emoji

Both tools return a `matrix.to` permalink to the event (the sent message, or the message reacted to). The MCP instructions tell Claude to end a channel-driven turn with just that link in the terminal instead of repeating the reply, which avoids paying for the same answer twice and lets you click through to the message from your terminal.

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

`spawn` starts a `claude-matrix` session for a directory in a new detached tmux window named after the project. It uses `--tmux-session`, then `$CLAUDE_MATRIX_TMUX_SESSION`, then the current tmux session, then the first existing one, and creates a `claude` session if there are none. It accepts the development-channels warning automatically. It does **not** answer the first-run workspace trust prompt; it reports that the window is waiting on it so a human can decide. `--prompt` becomes the new session's opening message. `spawn` refuses to start a second session for a project that already has one running unless you pass `--force`. Anything after `--` is passed through to `claude`.

Sessions started by the launcher get `CLAUDE_MATRIX_LAUNCHER` in their environment, and the plugin ships a `spawn` skill. Ask any session (for example from Matrix) to "spin up a session for X", and it picks the directory, runs `spawn` with your request as the opening prompt, and reports the window and room back to you.

### Managing sessions

Every session started with `spawn` is recorded in `~/.claude/channels/matrix/registry.json` (project, tmux session, extra `claude` args), so the launcher knows which sessions *should* exist. Sessions you started by hand are shown by `status` with a `*`, and `restart-all` adopts them into the registry.

```bash
claude-matrix status                 # state, project, tmux window and room for every session
claude-matrix stop vaycay            # /exit an idle session and unregister it
claude-matrix restart vaycay --wait  # restart one session (e.g. to pick up a new default model)
claude-matrix restart-all            # restart everything
claude-matrix restart-all -- --model opus   # ...with new claude args (saved to the registry)
claude-matrix up                     # start registered sessions that are down (boot recovery)
```

`<dir|name>` is either a path or the basename of a registered, running or known project. Ambiguous names are rejected with the candidates listed. States are `idle`, `busy` (mid-turn, or background agents running), `blocked` (a dialog or permission prompt is showing), `draft` (text in the input box), `unknown`, `running (no tmux)` and `down`. A session counts as idle only if its input box is positively found and empty (a greyed suggestion is fine), so nothing is ever typed into a dialog or over a draft.

- **`stop`/`restart`** type `/exit` into idle sessions only and never kill anything. Busy or blocked sessions are skipped, or with `--wait` polled every 5 seconds for up to 30 minutes until idle.
- **`--continue`:** restarts and `up` start `claude --continue`, which resumes the most recent conversation in that directory. A directory with no earlier conversation starts fresh.
- **Background runs:** `restart` and `restart-all` re-exec themselves detached (log: `~/.claude/channels/matrix/restart.log`) when run from inside a claude session or with `--detach`, so a tool timeout can't interrupt them half way. Once a session has exited it is always respawned, and SIGTERM/SIGHUP are deferred until that respawn finishes. A global lock serializes exits and spawns.
- **Registered args:** only your extra `claude` args are saved; `--continue`, `--resume`, `--new-room`, `--list` and the prompt are dropped. `-- ` with nothing after it clears them. Adopted sessions have their args read from `/proc`.
- **Self-restart:** if the session running the command is one of the targets, it is handled last and asynchronously. A detached helper waits for the session's current turn to finish, then restarts it, logging to `~/.claude/channels/matrix/restart-self.log`.

### Control daemon

`claude-matrix daemon` is an always-on process that listens in a "Claude control" room for commands. The room is created on first run (same settings as project rooms, linked into the space if one is set) and saved in `control.json`. Only users in `access.json` `allowedUsers` are obeyed.

| Command | Does |
|---|---|
| `!status` | list sessions |
| `!spawn <dir\|name> [--create] [prompt...]` | start a session; `--create` needs an absolute path |
| `!restart <dir\|name> [--wait]` | restart one session |
| `!restart-all [--wait]` | restart every session |
| `!stop <dir\|name>` | exit and unregister a session |
| `!up` | start registered sessions that are down |
| `!help` | list commands |

Commands run the launcher itself as a subprocess and the output comes back as a notice. History is not replayed, so commands sent while the daemon was down are ignored (this avoids re-running a stale `!restart-all`). On start the daemon runs `up` and posts to the control room if it started or failed to start anything. It never restarts running sessions on its own.

To run it at boot:

```bash
claude-matrix install-service   # writes ~/.config/systemd/user/claude-matrix.service, enables and starts it
journalctl --user -u claude-matrix -f
loginctl enable-linger $USER    # needed to start at boot without logging in
```

The unit uses `KillMode=process`, so stopping or restarting the daemon doesn't kill the tmux server that holds your sessions. A tmux server started by the service (for example by `up` after a reboot) has the service's environment: `PATH` is frozen at install time and there is no SSH agent. Rerun `install-service` after changing your `PATH`.

Lifecycle commands (`!spawn`, `!restart`, `!restart-all`, `!stop`, `!up`) run one at a time in a worker with no timeout, so `!status` and `!help` stay responsive while one is running. Bare names in `!spawn` only match known projects, never directories relative to the daemon's cwd.

### Spaces

Set `MATRIX_SPACE_ID` (a room ID or `#alias`) in `.env` to keep project rooms in a Matrix space:

```
MATRIX_SPACE_ID=!yourspace:example.com
```

New rooms are created with an `m.space.parent` event pointing at the space. On every launch, the project's room is also added to the space (`m.space.child`) if it isn't there already, so existing rooms get adopted too. The bot must be a member of the space with power to send `m.space.child`. The simplest way to get that is to have the bot create the space with your user in `additional_creators`. If linking fails, the launcher prints a warning and starts anyway.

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

The indicator clears as soon as Claude's reply is sent, and also on a failed reply attempt so it can never get stuck on. A plugin `Stop` hook also clears it when Claude's turn ends, so a turn that finishes with only a reaction, or with no Matrix output at all, doesn't leave the bot "typing". (The hook finds its session's server through `~/.claude/channels/matrix/sessions/<claude pid>.pid` and signals it with `SIGUSR2`; Linux only.) As a backstop, each working session's lease expires after 10 minutes, and Matrix expires the notification automatically after 30 seconds without a refresh.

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

## Process lifecycle

The plugin server exits when its parent Claude Code session goes away, either when stdin closes or when it is reparented, which a 5-second watchdog checks. Without this, a session that exits without signalling its MCP server would leave an orphaned multiplexer owner. That process holds `mux.lock` and silently stalls message delivery to every newer session. When the owner exits, a remaining client takes over and resumes from the saved sync token, so no messages are lost.

## Development

Run tests from the plugin directory:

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
