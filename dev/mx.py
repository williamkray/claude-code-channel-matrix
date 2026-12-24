#!/usr/bin/env python3
"""Dev-harness Matrix driver (stdlib). Uses ONLY the harness state dir (token copy in <root>/channels/.env).

  mx.py <channels-dir> say <text>          post m.text as the bot into the harness control room
  mx.py <channels-dir> ask <text> [secs]   say + print the bot's reply notices (waits for them to settle)
  mx.py <channels-dir> dump [n]            last n control-room messages, oldest first
  mx.py <channels-dir> joined              joined room ids (sorted)
  mx.py <channels-dir> rooms               room ids of the harness (rooms.json + control.json)
  mx.py <channels-dir> cleanup [--dry-run] leave + forget every harness room (never touches anything else; refuses any
                                           room id that also appears in the REAL rooms.json / control.json)
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REAL = Path.home() / ".claude/channels/matrix"


def guard(chan: Path):
    r = chan.resolve()
    if not str(r).startswith("/tmp/cmtest") or r.name != "channels":
        sys.exit(f"mx.py: refusing channels dir {r}")
    return r


def load(chan: Path):
    env = {}
    for line in (chan / ".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    if env.get("MATRIX_SPACE_ID"):
        sys.exit("mx.py: harness .env must not set MATRIX_SPACE_ID")
    return env


class C:
    def __init__(self, env):
        self.base = env["MATRIX_HOMESERVER_URL"].rstrip("/") + "/_matrix/client/v3"
        self.tok = env["MATRIX_ACCESS_TOKEN"]
        self.bot = env["MATRIX_BOT_USER_ID"]

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.tok, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return {"error": e.code, "detail": e.read().decode(errors="replace")[:200]}


q = lambda s: urllib.parse.quote(s, safe="")


def rooms_of(chan: Path):
    ids = []
    try:
        for v in json.loads((chan / "rooms.json").read_text()).values():
            ids.append(v["room_id"])
    except (OSError, ValueError):
        pass
    try:
        ids.append(json.loads((chan / "control.json").read_text())["room_id"])
    except (OSError, ValueError, KeyError):
        pass
    return list(dict.fromkeys(ids))


def protected_rooms(real: Path = REAL) -> set:
    """Room ids of the REAL installation (read-only look at its rooms.json / control.json): never left or forgotten."""
    return set(rooms_of(real))


def cleanup_plan(chan: Path, real: Path = REAL):
    """(to_clean, refused): the harness rooms, split by whether the real installation also uses them."""
    prot = protected_rooms(real)
    ids = rooms_of(chan)
    return [r for r in ids if r not in prot], [r for r in ids if r in prot]


def control(chan):
    return json.loads((chan / "control.json").read_text())["room_id"]


def msgs(c, room, n=50):
    r = c.call("GET", f"/rooms/{q(room)}/messages?dir=b&limit={n}")
    return list(reversed(r.get("chunk", [])))


def show(ev):
    b = ev.get("content", {})
    ts = time.strftime("%H:%M:%S", time.localtime(ev.get("origin_server_ts", 0) / 1000))
    return f"[{ts}] {ev.get('sender', '?').split(':')[0]} {b.get('msgtype', ev.get('type'))}: {b.get('body', '')}"


def main():
    chan = guard(Path(sys.argv[1]))
    cmd, rest = sys.argv[2], sys.argv[3:]
    c = C(load(chan))
    if cmd in ("say", "ask"):
        room = control(chan)
        t0 = int(time.time() * 1000)
        r = c.call("PUT", f"/rooms/{q(room)}/send/m.room.message/{int(time.time() * 1e6)}", {"msgtype": "m.text", "body": rest[0]})
        if cmd == "say":
            print(r.get("event_id", r))
            return
        limit = float(rest[1]) if len(rest) > 1 else 60
        end, seen, quiet_since = time.time() + limit, [], None
        while time.time() < end:
            time.sleep(1.0)
            new = [e for e in msgs(c, room) if e.get("origin_server_ts", 0) > t0 and e["sender"] == c.bot
                   and e["content"].get("msgtype") == "m.notice"]
            if [e['event_id'] for e in new] != [e['event_id'] for e in seen]:
                seen, quiet_since = new, time.time()
            final = [e for e in seen if not e["content"].get("body", "").startswith("⏳")]
            if final and time.time() - quiet_since > 2.0:
                break
        for e in seen:
            print(e["content"].get("body", ""))
        if not seen:
            print("(no reply)")
    elif cmd == "dump":
        for e in msgs(c, control(chan), int(rest[0]) if rest else 50):
            print(show(e))
    elif cmd == "joined":
        print("\n".join(sorted(c.call("GET", "/joined_rooms").get("joined_rooms", []))))
    elif cmd == "rooms":
        print("\n".join(rooms_of(chan)))
    elif cmd == "cleanup":
        todo, refused = cleanup_plan(chan)
        for room in refused:
            print(f"{room} REFUSED (also a real room; not left/forgotten)")
        if "--dry-run" in rest:
            for room in todo:
                print(f"{room} would leave+forget")
            return
        for room in todo:
            a = c.call("POST", f"/rooms/{q(room)}/leave", {})
            b = c.call("POST", f"/rooms/{q(room)}/forget", {})
            print(f"{room} leave={'ok' if 'error' not in a else a} forget={'ok' if 'error' not in b else b}")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
