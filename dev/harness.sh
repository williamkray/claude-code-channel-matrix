#!/bin/bash
# Isolated dev harness for claude-matrix (own tmux server, own state dir, fake claude).
#   harness.sh up            create <root>, copy .env/access.json, 3 projects, fake claude (idempotent)
#   harness.sh cmt ARGS...   run claude-matrix under the scrubbed env -i environment (the ONLY way to run it)
#   harness.sh env           print the env -i prefix
#   harness.sh tmux ARGS...  tmux against the HARNESS socket only
#   harness.sh daemon-start | daemon-stop
#   harness.sh clean         stop daemon, kill harness tmux server, leave+forget rooms, copy evidence out, rm root
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
H=/tmp/cmtest
SOCK=$H/tmux.sock
REAL=$HOME/.claude/channels/matrix
EVID_OUT=/tmp/cmtest-evidence

# Refuse a pre-existing path that is a symlink, not a directory, or not owned by us (a planted /tmp dir would
# receive the bot token copy, or be rm -rf'd).
guard_dir() {
  local d=$1
  if [ -L "$d" ] || { [ -e "$d" ] && { [ ! -d "$d" ] || [ ! -O "$d" ]; }; }; then
    echo "harness: refusing $d (symlink, not a directory, or not owned by $(id -un))" >&2
    exit 1
  fi
  return 0
}

envprefix() {
  printf '%s\n' env -i "HOME=$H/home" "USER=${USER:-wreck}" LANG=C.UTF-8 TERM=xterm SHELL=/bin/bash \
    "PATH=$H/bin:/usr/local/bin:/usr/bin:/bin" "MATRIX_CHANNELS_DIR=$H/channels" "CLAUDE_MATRIX_TMUX_SOCKET=$SOCK" \
    CLAUDE_MATRIX_TMUX_SESSION=cmtest CLAUDE_MATRIX_SCOPE_TMUX_SESSION=cmtest "CLAUDE_MATRIX_SCOPE_ROOT=$H" \
    "CLAUDE_MATRIX_DAEMON_LOG=$H/daemon.log" "CLAUDE_MATRIX_TMUX_LOG=$H/tmux.log" CLAUDE_MATRIX_WATCH_INTERVAL="${CMT_INTERVAL:-4}" \
    "FAKE_CLAUDE_STATE=$H/state" "CLAUDE_MATRIX_PLUGIN_DIR=$REPO/plugins/matrix-channel"
}

cmt() {
  [ -d "$H/channels" ] || { echo "harness not up" >&2; return 1; }
  case "${1:-}" in install-service) echo "harness: refusing install-service" >&2; return 1;; esac
  [ "$(readlink -f "$H/channels")" = "/tmp/cmtest/channels" ] || { echo "harness: bad channels dir" >&2; return 1; }
  mapfile -t P < <(envprefix)
  local bin="$REPO/bin/claude-matrix"
  if [ -n "${CMT_BIN:-}" ]; then  # V11 only: an OLD copy of the script, which must live inside the harness root
    case "$(readlink -f "$CMT_BIN")" in "$H"/*) bin=$(readlink -f "$CMT_BIN");; *) echo "harness: CMT_BIN must be under $H" >&2; return 1;; esac
  fi
  "${P[@]}" "$bin" "$@"
}

htmux() {
  [ -S "$SOCK" ] || { echo "harness tmux server not running" >&2; return 1; }
  tmux -S "$SOCK" "$@"
}

mx() { python3 "$REPO/dev/mx.py" "$H/channels" "$@"; }

up() {
  umask 077
  guard_dir "$H"
  [ -d "$H" ] || mkdir -m 700 "$H"  # no -p: fails rather than following something planted in the meantime
  chmod 700 "$H"
  mkdir -p "$H"/{channels,home,bin,state,evidence,projects}
  [ -f "$H/channels/.env" ] || grep_env
  [ -f "$H/channels/access.json" ] || cp "$REAL/access.json" "$H/channels/access.json"
  cp "$REPO/dev/fake_claude.py" "$H/fake_claude.py"
  printf '#!/bin/bash\nexec -a claude python3 %s/fake_claude.py "$@"\n' "$H" > "$H/bin/claude"
  chmod 700 "$H/bin/claude"
  # tmux shim: even a script that predates CLAUDE_MATRIX_TMUX_SOCKET (the V11 rollback copy) can only reach the harness server
  printf '#!/bin/bash\nexec /usr/bin/tmux -S %s "$@"\n' "$SOCK" > "$H/bin/tmux"
  chmod 700 "$H/bin/tmux"
  [ -f "$H/state/ctl.json" ] || echo '{}' > "$H/state/ctl.json"
  for p in alpha beta gamma; do
    if [ ! -d "$H/projects/$p/.git" ]; then mkdir -p "$H/projects/$p"; git init -q -b main "$H/projects/$p"; fi
    if /usr/bin/grep -q "\"/[^\"]*/$p\"" "$REAL/rooms.json" "$REAL/registry.json" 2>/dev/null; then echo "warning: real project named $p exists" >&2; fi
  done
  [ -f "$H/evidence/joined-before.txt" ] || mx joined > "$H/evidence/joined-before.txt"
  chmod -R go-rwx "$H"
  echo "harness up at $H"
}

grep_env() {
  /usr/bin/grep -v '^MATRIX_SPACE_ID=' "$REAL/.env" > "$H/channels/.env"
  chmod 600 "$H/channels/.env"
  ! /usr/bin/grep -q SPACE "$H/channels/.env" || { echo "space id still present" >&2; exit 1; }
}

daemon_start() {
  [ -f "$H/daemon.pid" ] && kill -0 "$(cat "$H/daemon.pid")" 2>/dev/null && { echo "daemon already running ($(cat "$H/daemon.pid"))"; return; }
  mapfile -t P < <(envprefix)
  setsid "${P[@]}" "$REPO/bin/claude-matrix" daemon >> "$H/daemon.log" 2>&1 < /dev/null &
  echo $! > "$H/daemon.pid"
  echo "daemon pid $(cat "$H/daemon.pid")"
}

daemon_stop() {
  if [ -f "$H/daemon.pid" ]; then
    pid=$(cat "$H/daemon.pid")
    # only kill it if it really is the harness daemon (cwd-independent: check state dir in its environ)
    if /usr/bin/grep -qx "MATRIX_CHANNELS_DIR=$H/channels" < <(tr '\0' '\n' < /proc/$pid/environ 2>/dev/null); then  # (no pipe: pipefail + grep -q SIGPIPE)
      kill "$pid" || true; for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" || true; fi
      echo "daemon $pid stopped"
    fi
    rm -f "$H/daemon.pid"
  fi
}

clean() {
  [ -d "$H" ] || { echo "nothing to clean"; return 0; }
  guard_dir "$H"
  guard_dir "$EVID_OUT"
  daemon_stop
  if [ -S "$SOCK" ]; then tmux -S "$SOCK" kill-server 2>/dev/null || true; echo "harness tmux server killed"; fi
  # leftover fake claudes (cwd under the harness root only)
  for d in /proc/[0-9]*; do
    c=$(readlink "$d/cwd" 2>/dev/null) || continue
    case "$c" in "$H"/*) if /usr/bin/grep -q '^claude ' < <(tr '\0' ' ' < "$d/cmdline" 2>/dev/null); then kill -9 "${d#/proc/}" 2>/dev/null || true; fi;; esac
  done
  mkdir -p "$EVID_OUT"; chmod 700 "$EVID_OUT"
  if [ -f "$H/channels/.env" ]; then
    # a failing Matrix call must never leave the token copy behind: report and carry on to the rm
    mx rooms > "$EVID_OUT/rooms-created.txt" || echo "WARNING: could not list harness rooms" >&2
    cat "$EVID_OUT/rooms-created.txt"
    mx cleanup | tee "$EVID_OUT/rooms-cleanup.txt" || echo "WARNING: room cleanup failed" >&2
    mx joined > "$EVID_OUT/joined-after.txt" || echo "WARNING: could not list joined rooms" >&2
  fi
  cp -r "$H/evidence/." "$EVID_OUT/" 2>/dev/null || true
  cp "$H/daemon.log" "$H/tmux.log" "$EVID_OUT/" 2>/dev/null || true
  rm -f "$H/channels/.env"
  rm -rf "$H"
  echo "harness root removed"
}

case "${1:-}" in
  up) up;;
  cmt) shift; cmt "$@";;
  env) envprefix | tr '\n' ' '; echo;;
  tmux) shift; htmux "$@";;
  mx) shift; mx "$@";;
  daemon-start) daemon_start;;
  daemon-stop) daemon_stop;;
  clean) clean;;
  *) sed -n 2,9p "$0"; exit 2;;
esac
