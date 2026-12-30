---
name: spawn
description: Start a new Claude Code session with its own Matrix room for a project, in a tmux window. Use when the user asks (often via Matrix) to spin up, start, or open a session/agent for a project or directory.
---

# Spawn a Claude session for a project

The launcher is at `$CLAUDE_MATRIX_LAUNCHER` (set by `claude-matrix`). If it is unset, tell the user this session wasn't started via claude-matrix and ask for the launcher path.

## Steps

1. **Pick the directory.** Resolve the project the user names to an existing directory (search their usual code dirs, e.g. `ls ~/Code`; repos may also live elsewhere, so check what the user said). If genuinely ambiguous, ask. For a brand-new project, follow the user's existing layout conventions (e.g. sibling projects of the same kind) and pass `--create`; mention the chosen path in your reply.

2. **Run the launcher:**

   ```
   "$CLAUDE_MATRIX_LAUNCHER" spawn <dir> [--create] --prompt "<opening prompt>"
   ```

3. **Write the opening prompt.** The new session has none of this conversation, so make it self-contained:
   - Relay the user's request faithfully.
   - Say it was relayed from the user via another session.
   - If the request is open-ended, ask it to start with a plan/questions rather than code.
   - End with: "Reply in this project's Matrix room (its id is in $MATRIX_ROOM_IDS) with the reply tool."

4. **Interpret the output.**
   - For folders under the spawn roots (default `~/Code`) the launcher answers the workspace trust prompt itself, unless the folder has executable project config (hooks, MCP servers, a `.git` file). If it still reports the trust prompt (the launcher prints why on stderr: outside the spawn roots, executable config, or `auto_trust` off), tell the user the session is waiting on it. Do NOT answer it yourself unless the user explicitly says to trust that folder. If they do: `tmux send-keys -t <window_id> Down`, verify with `tmux capture-pane -p -t <window_id>` that `❯ Yes, I trust this folder` is selected, then `tmux send-keys -t <window_id> Enter`. The launcher's dev-channels auto-accept is no longer running at that point, so after trust, capture-pane again and press Enter on the dev-channels prompt if shown.
   - If it refuses because a session is already running, tell the user instead of using `--force`, unless they asked for a second session.

5. **Report back:** the tmux window, directory, room id, and that the user should accept the room invite if the room is new.

## Related

`"$CLAUDE_MATRIX_LAUNCHER" status` lists the registered and running sessions (state, tmux window, room). To restart sessions (e.g. after a model change), use `"$CLAUDE_MATRIX_LAUNCHER" restart <dir|name>` or `restart-all` rather than typing `/exit` manually. They only touch idle sessions and handle the calling session last, after its turn ends. From inside a session they detach into the background and log to `~/.claude/channels/matrix/restart.log`.
