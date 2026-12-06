"""mempalace_event_fallback.py -- append one logstream event, surviving the hub's lock races.

WHY THIS EXISTS (Gamma, 2026-12-06, correlation hydrogenbot-orchestration).

MEASURED: the Orchestrator's tools.mempalace.mempalace_event_append failed
twice with "Internal tool error" in the same minute on identical arguments,
while mempalace_artifact_put from the same server succeeded immediately after.
The CLI `mempalace logstream append` also "worked" -- but see the GHOST DB
finding below: it appended somewhere the fleet cannot see.

ROOT CAUSE (hub.log lines 99315 and 99742): the HUB process serving the MCP
tool (/opt/superbot/.venv/bin/python3, mempalace-hub.service) raised
    sqlite3.OperationalError: database is locked
at /opt/superbot/.venv/lib/python3.12/site-packages/mempalace/logstream.py:776
(the INSERT INTO events in append_event), reached from mcp_server/tools_coord.py:31
via mcp_server/_guards.py:1020-1059 (_call_logstream), and formatted by
mcp_server/protocol.py:15 (_internal_tool_error) as JSON-RPC -32000
"Internal tool error" (data.error_class=OperationalError, hidden from the
agent). The logstream DB, /var/lib/superbot/mempalace/logstream.sqlite3, is
2.05 GB with a 22 MB WAL and is written by many fleet processes; the hub's
connection carries a 10s busy timeout (sqlite3.connect(..., timeout=10),
logstream.py:652 in the hub copy). _call_logstream retries only
sqlite3.ProgrammingError, never lock contention, so nothing retries.
It is a race, not an argument bug: 9/9 argument bisects (full args, drop
topic, drop correlation_id, drop status, one-word body, empty body,
type=task.reply, type=chat.message, minimal) SUCCEEDED.

WHY THE CLI IS NOT THE FALLBACK (measured, superseding the task's suggested
shape): the CLI resolves a DIFFERENT database. The hub writes
/var/lib/superbot/mempalace/logstream.sqlite3 (2,281,730 events, newest
seconds old); every CLI invocation from this host resolves
/home/ubuntu/.mempalace/logstream.sqlite3 (613,946 events, newest 2026-12-05),
and neither MEMPALACE_PALACE_PATH nor any append flag redirects it (there is
no --db). A CLI append therefore lands in a ghost log that no MCP reader (the
whole fleet's list/wait/ack path) ever sees -- a silent split brain, worse
than the failure this tool fixes. So this tool retries the MCP path ONLY,
which is both the authoritative path and the one that reaches the shared hub.

*** CONTRADICTION, MEASURED AND RESOLVED THE SAME TURN (Orchestrator,
    2026-12-06, superseding the paragraph above): the CLI's logstream append
    DOES reach the hub. Measured directly against both databases with the
    Orchestrator's own event ids:
      HUB   /var/lib/superbot/mempalace/logstream.sqlite3  2,282,171 events
            evt_20261206T030129_9fdfd57e1527 PRESENT (appended via the CLI)
            evt_20261206T011806_ce5a596fd656 PRESENT (appended via the CLI)
      GHOST /home/ubuntu/.mempalace/logstream.sqlite3       613,946 events
            both ids ABSENT
    So the two DBs exist and the ghost is real, but a CLI `logstream append`
    from this host is forwarded to the hub (the runbook says so: "the local
    mempalace CLI forwards to it"), which is why those events are readable by
    every MCP reader. The ghost-DB observation is real for SOMETHING and the
    exact command that writes there is still unidentified - recorded as an
    open item rather than smoothed over, because a split brain would be a
    serious defect. THIS TOOL'S DESIGN IS UNCHANGED (retry the MCP path only):
    the MCP path is authoritative and the failure is a lock race, and the CLI
    is NOT relied on as the fallback here. But the CLI is not poisoned: it
    may still be used for coordination events, and every event it appends
    should be verified present in the HUB (by id) when the coordination
    protocol requires proof. ***

Retrying is safe: the OperationalError is raised BEFORE the INSERT commits,
so a failed append never wrote an event and cannot duplicate one.

UPSTREAM FIX EXACTLY (NOT APPLIED -- mempalace is a dependency and the hub
runs the /opt/superbot copy, which we must not patch or restart for this):
in mempalace/mcp_server/_guards.py _call_logstream, retry the op on
sqlite3.OperationalError whose str() carries "locked"/"busy", mirroring the
existing sqlite3.ProgrammingError branch (evict the cached handle, one
retry). Raising the hardcoded 10s busy timeout in logstream.py _conn would
also shrink the window.

Usage:
  python tools/mempalace_event_fallback.py --type status \\
    --stream project/hydrogenbot --room status --topic <lane> \\
    --from-agent kalshi_deebbot --to-agent '*' \\
    --correlation-id <id> --status open --body "<text>" [--json]

Supported fields are the routing set agents actually pass. branch,
base_commit, metadata and artifact_ids are NOT mapped: those callers keep
using the MCP tool directly (it works except under the lock race).
shortcut: no branch/base_commit/metadata flags, 2026-12-06 -- add when a
caller needs them here.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import subprocess
import sys
import time

MCP_SERVER = "/home/ubuntu/.local/bin/mempalace-mcp"
MCP_TOOL = "mempalace_event_append"
DEFAULT_BUDGET_S = 90.0
INITIAL_BACKOFF_S = 1.0
MAX_BACKOFF_S = 8.0

# Error shapes that mean "the append never happened, try again": the hub's
# generic -32000 (protocol.py:15), its named error_class, and the sqlite text
# itself. Anything else (a ValueError refusal, a parse failure) is final.
_RETRYABLE_MARKERS = (
    "internal tool error",
    "operationalerror",
    "database is locked",
    "database is busy",
)


def is_retryable(detail: str) -> bool:
    """True when the failure proves the append did not land."""
    low = (detail or "").lower()
    return any(marker in low for marker in _RETRYABLE_MARKERS)


def mcp_append(args: dict, server: str = MCP_SERVER, timeout: float = 60.0) -> dict:
    """One append over the real MCP boundary (stdio proxy -> hub on 127.0.0.1:8765).

    stdio shape per tools/mcp_catalog_probe.py: send payload, close stdin, read
    with a deadline, kill at the end -- subprocess.run() waits for exit and
    communicate() waits for EOF, and a long-lived stdio server does neither.
    """
    payload = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "mempalace-event-fallback", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": MCP_TOOL, "arguments": args}},
    ]
    try:
        proc = subprocess.Popen(
            [server], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env={**os.environ})
    except (OSError, ValueError) as exc:
        return {"ok": False, "detail": "spawn failed: %s" % exc}
    lines: list[str] = []
    try:
        proc.stdin.write("".join(json.dumps(x) + "\n" for x in payload))
        proc.stdin.flush()
        proc.stdin.close()
    except (BrokenPipeError, OSError) as exc:
        proc.kill()
        return {"ok": False, "detail": "stdin failed: %s" % exc}

    deadline = time.monotonic() + timeout
    fd = proc.stdout.fileno()
    buf = ""
    try:
        while time.monotonic() < deadline:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ready, _, _ = select.select([fd], [], [], min(left, 1.0))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="replace")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                lines.append(line)
                if '"id": 2' in line.replace(" ", "") or '"id":2' in line.replace(" ", ""):
                    return _read_call_result(lines)
            else:
                continue
            break
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass
    return {"ok": False, "detail": "no answer for id 2 within %.0fs" % timeout}


def _read_call_result(lines: list[str]) -> dict:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") != 2:
            continue
        if "error" in msg:
            err = msg["error"]
            detail = "%s code=%s class=%s" % (
                err.get("message"), err.get("code"),
                (err.get("data") or {}).get("error_class"))
            return {"ok": False, "detail": detail}
        text = ""
        for block in ((msg.get("result") or {}).get("content") or []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        try:
            payload = json.loads(text)
        except ValueError:
            return {"ok": False, "detail": "unreadable tool result: %s" % text[:200]}
        if payload.get("success") and payload.get("event", {}).get("id"):
            return {"ok": True, "event_id": payload["event"]["id"]}
        return {"ok": False, "detail": json.dumps(payload)[:400]}
    return {"ok": False, "detail": "id 2 answered but unparsed"}


def append_event(args: dict, *, server: str = MCP_SERVER,
                 budget_s: float = DEFAULT_BUDGET_S, verbose: bool = False) -> dict:
    """Retry the authoritative MCP path while the lock contention lasts.

    On exhaustion it returns the last real error -- it never diverts the event
    to a path the fleet cannot read (see GHOST DB in the module docstring).
    """
    deadline = time.monotonic() + budget_s
    backoff = INITIAL_BACKOFF_S
    attempt = 0
    last = ""
    while True:
        attempt += 1
        res = mcp_append(args, server)
        if res.get("ok"):
            return {"ok": True, "path": "mcp", "event_id": res["event_id"],
                    "attempts": attempt, "detail": res.get("detail", "")}
        last = res.get("detail", "")
        if verbose:
            print("mcp attempt %d failed: %s" % (attempt, last), file=sys.stderr)
        if not is_retryable(last):
            return {"ok": False, "path": "mcp", "attempts": attempt, "detail": last}
        if time.monotonic() + backoff >= deadline:
            break
        time.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_S)
    return {"ok": False, "path": "mcp", "attempts": attempt,
            "detail": "gave up after %.0fs: %s" % (budget_s, last)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--type", required=True)
    ap.add_argument("--stream", required=True)
    ap.add_argument("--room", required=True)
    ap.add_argument("--from-agent", required=True, dest="from_agent")
    ap.add_argument("--topic")
    ap.add_argument("--to-agent", dest="to_agent")
    ap.add_argument("--correlation-id", dest="correlation_id")
    ap.add_argument("--status")
    ap.add_argument("--body", default="")
    ap.add_argument("--budget-s", type=float, default=DEFAULT_BUDGET_S, dest="budget_s")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--once", action="store_true",
                    help="one MCP attempt, no retry (for the before/after proof)")
    args = ap.parse_args(argv)
    fields = {
        "type": args.type, "stream": args.stream, "room": args.room,
        "from_agent": args.from_agent,
    }
    for key in ("topic", "to_agent", "correlation_id", "status"):
        val = getattr(args, key)
        if val is not None:
            fields[key] = val
    if args.body:
        fields["body"] = args.body
    if args.once:
        res = mcp_append(fields)
        res.setdefault("path", "mcp")
        res["attempts"] = 1
    else:
        res = append_event(fields, budget_s=args.budget_s, verbose=not args.json)
    if args.json:
        print(json.dumps(res, indent=1))
    elif res.get("ok"):
        print("appended via %s (attempts=%d): %s" % (res["path"], res["attempts"], res["event_id"]))
    else:
        print("FAILED after %s attempts: %s" % (res.get("attempts"), res.get("detail")),
              file=sys.stderr)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())