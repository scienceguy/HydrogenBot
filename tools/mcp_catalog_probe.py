"""mcp_catalog_probe.py -- drive the real MCP handshake for every configured
server, and report WHY a namespace is absent instead of "it was gone".

WHY THIS TOOL EXISTS (research round 20; provenance in goal_objective.txt).

MEASURED, TWICE THIS SESSION: whole MCP namespaces vanished from the Code Mode
catalog for a full turn - `mempalace` (which broke kg_add entirely and forced
KG facts to be filed as artifacts), then `n8n` and `polymarket-us-mcp`. Each time
the diagnosis was done by hand, over multiple calls, and one of them was
initially mis-diagnosed: `systemctl --user show` returned MainPID=0 and I nearly
recorded "the dry units are not running" when they were active SYSTEM units.

AN UPSTREAM ISSUE DESCRIBES THE EXACT SYMPTOM (anomalyco/opencode#48196,
fetched): "Local MCP servers... intermittently fail to register their tools with
the active session, with no error or warning surfaced anywhere", including
"server process confirmed alive (pgrep/ps aux match, uptime matches session
start) but zero of its tools were ever available - handshake apparently never
completed or was dropped". GITHUB'S MCP DEBUGGING GUIDE (fetched) gives the
three causes for "server starts but tools don't appear": tools not enabled in
config, the server does not expose `tools/list`, or the initialization handshake
fails. AND FAST.IO (fetched) gives the three layers that answer them: Liveness
(is it running), Readiness (can it talk JSON-RPC), Functional status (can its
dependencies work) - warning that without all three you get "zombie servers:
processes that exist but cannot perform work".

MEASURED ON THIS HOST'S OWN CONFIG, THIS ROUND: opencode.json carries 20 MCP
servers; `firecrawl` is `enabled=false` (so its catalog "flapping" was a config
state, not a mystery) while mempalace/n8n/polymarket-us-mcp are `enabled=true`
(so their absence was the handshake/registration class, not config). One
documented cause is additionally RULED OUT by inspection: ha-mcp#1743 records
that a server-name key containing parentheses makes a client drop every tool
while still showing "connected" - none of our 20 keys contain parentheses.

WHAT THIS PROBE REPORTS, per server - FOUR DISTINGUISHABLE OUTCOMES, never a
silent pass:
  config_disabled       enabled=false in opencode.json (a config answer, not a probe answer)
  spawn_or_handshake    the command would not start, or initialize/notifications failed
  handshake_ok_no_tools the handshake completed but tools/list returned zero tools
  tools_listed          N tools registered (N reported)

That is the difference between "the server is dead", "the client never shook
hands", and "the server has nothing to sell" - three different repairs.

Exit-code contract (latchkey.dev exit-code reference, fetched): 0 = every
enabled server listed tools; 1 = at least one enabled server failed; 2 = usage
error. A 404 of an MCP namespace then costs one command, not a turn.

The probe is READ-ONLY by design: `initialize`, `notifications/initialized` and
`tools/list` write nothing, bill nothing and send nothing.
"""

from __future__ import annotations

import argparse
import json
import time as _time
import subprocess
import sys
from pathlib import Path

DEFAULT_CONFIG = Path.home() / ".config/opencode/opencode.json"
HANDSHAKE_TIMEOUT_S = 60.0  # matches mcp.timeout.catalog (60000ms) in opencode.json


def _servers(config_path: Path) -> tuple[dict, str]:
    if not config_path.exists():
        return {}, "config not found: %s" % config_path
    try:
        raw = json.loads(config_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        return {}, "config unreadable: %s" % str(exc)[:120]
    servers = ((raw.get("mcp") or {}).get("servers") or {})
    return {k: v for k, v in servers.items() if isinstance(v, dict)}, "ok"


def probe_one(name: str, cfg: dict) -> dict:
    """Drive the handshake for one server; never raises, never a silent pass."""
    if cfg.get("enabled") is False:
        return {"server": name, "state": "config_disabled",
                "why": "enabled=false in opencode.json: a config answer, not a "
                       "server failure - this is what firecrawl was"}
    cmd = cfg.get("command") or cfg.get("args")
    if not cmd or not isinstance(cmd, list) or not cmd:
        return {"server": name, "state": "config_disabled",
                "why": "no command list in config (a url/remote server this "
                       "probe cannot drive over stdio)"}
    env = dict(cfg.get("environment") or cfg.get("env") or {})
    payload = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "mcp-catalog-probe", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    # A stdio MCP server ANSWERS and keeps running - it does not necessarily
    # exit after the handshake, so neither subprocess.run() (waits for exit) nor
    # communicate() (waits for EOF) can drive it. Both of my first two versions
    # mis-reported healthy long-lived servers as hung. The correct shape: send
    # the payload, close stdin, then read with a DEADLINE and kill at the end.
    import os as _os
    import select as _select

    class _Hung(Exception):
        pass

    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
            env={**_os.environ, **{k: str(v) for k, v in env.items()}},
        )
    except (OSError, ValueError) as exc:
        return {"server": name, "state": "spawn_or_handshake",
                "why": "could not run %r: %s" % (cmd[0], str(exc)[:120])}

    lines: list[str] = []
    errbuf = [""]
    try:
        proc.stdin.write("".join(json.dumps(x) + "\n" for x in payload))
        proc.stdin.flush()
        proc.stdin.close()
    except (BrokenPipeError, OSError) as exc:
        try:
            proc.kill()
        except Exception:
            pass
        return {"server": name, "state": "spawn_or_handshake",
                "why": "child closed stdin early: %s" % str(exc)[:120]}

    deadline = _time.monotonic() + HANDSHAKE_TIMEOUT_S
    fd = proc.stdout.fileno()
    buf = ""
    try:
        while _time.monotonic() < deadline:
            left = deadline - _time.monotonic()
            if left <= 0:
                break
            ready, _, _ = _select.select([fd], [], [], min(left, 1.0))
            if not ready:
                continue
            chunk = _os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="replace")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                lines.append(line)
                # stop as soon as the answer we need has arrived
                if '"id": 2' in line.replace(" ", "") or '"id":2' in line.replace(" ", ""):
                    break
            else:
                continue
            break
    finally:
        # KILL FIRST, then read stderr. My first version read stderr before
        # killing, and stderr.read() blocks until EOF - which never comes from a
        # server that answered nothing and keeps running, so a single silent
        # server hung the whole probe past every deadline.
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass
        try:
            if proc.stderr is not None:
                errbuf[0] = proc.stderr.read(4000)
        except Exception:
            pass

    tools = None
    saw_initialize = False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") == 1 and "result" in msg:
            saw_initialize = True
        if msg.get("id") == 2 and "result" in msg:
            tools = (msg["result"] or {}).get("tools") or []
    if not saw_initialize:
        return {"server": name, "state": "spawn_or_handshake",
                "why": "no initialize response: handshake never completed "
                       "(stdout %d bytes, stderr %r)"
                       % (len(lines), errbuf[0].strip()[:160])}
    if tools is None:
        return {"server": name, "state": "spawn_or_handshake",
                "why": "handshake ok but tools/list never answered"}
    if not tools:
        return {"server": name, "state": "handshake_ok_no_tools",
                "why": "handshake completed and tools/list answered with ZERO "
                       "tools: the server has nothing to sell, which is a "
                       "different repair from a dead server"}
    return {"server": name, "state": "tools_listed", "tools": len(tools),
            "sample": sorted(t.get("name", "?") for t in tools)[:5],
            "why": "%d tools registered over a real handshake" % len(tools)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--server", action="append", default=None,
                    help="probe only this server (repeatable)")
    args = ap.parse_args(argv)

    servers, note = _servers(Path(args.config))
    if note != "ok":
        print(json.dumps({"error": note}, indent=1))
        return 2
    names = args.server or sorted(servers)
    results = [probe_one(n, servers[n]) for n in names]
    summary = {}
    for r in results:
        summary[r["state"]] = summary.get(r["state"], 0) + 1
    failed = [r for r in results if r["state"] in ("spawn_or_handshake",
                                                   "handshake_ok_no_tools")]
    print(json.dumps({"servers": len(results), "summary": summary,
                      "failed": failed, "results": results}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())