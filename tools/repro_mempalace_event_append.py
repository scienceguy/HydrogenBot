"""repro_mempalace_event_append.py -- drive mempalace_event_append over the
SAME MCP boundary the agent sessions use, and report the exact JSON-RPC error.

WHY THIS EXISTS (Gamma, 2026-12-06): the Orchestrator got
"MCP tool mempalace_event_append ... failed: Internal tool error" twice with
identical arguments, while mempalace_artifact_put from the SAME server
succeeded immediately afterwards and the CLI `mempalace logstream append`
worked. "Internal tool error" is mempalace's generic -32000 (protocol.py
_internal_tool_error), which hides the exception class from the client but
logs it. This driver keeps the full JSON-RPC response so error_class is
visible instead of guessed.

stdio shape copied from tools/mcp_catalog_probe.py: send the payload, close
stdin, then read with a DEADLINE and kill -- subprocess.run() waits for exit
and communicate() waits for EOF, and a long-lived stdio server does neither.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import subprocess
import sys
import time

DEFAULT_SERVER = "/home/ubuntu/.local/bin/mempalace-mcp"

BODY = ("Gamma repro: mempalace_event_append over the MCP boundary. "
        "Padding so the body matches the ~1.4 KB the Orchestrator sent. "
        + "x" * 1200)


def drive(server: str, args: dict, timeout: float = 60.0) -> dict:
    payload = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "gamma-repro", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "mempalace_event_append", "arguments": args}},
    ]
    proc = subprocess.Popen(
        [server], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
        env={**os.environ},
    )
    lines: list[str] = []
    try:
        proc.stdin.write("".join(json.dumps(x) + "\n" for x in payload))
        proc.stdin.flush()
        proc.stdin.close()
    except (BrokenPipeError, OSError) as exc:
        proc.kill()
        return {"ok": False, "why": "stdin write failed: %s" % exc}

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
                    return _summarize(lines)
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
    return {"ok": False, "why": "no answer for id 2 within %.0fs; lines=%d"
            % (timeout, len(lines)), "raw": lines[-3:]}


def _summarize(lines: list[str]) -> dict:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") == 2:
            if "error" in msg:
                return {"ok": False, "jsonrpc_error": msg["error"]}
            return {"ok": True, "result": msg.get("result")}
    return {"ok": False, "why": "id 2 answered but unparsed", "raw": lines[-3:]}


CASES = {
    "full": dict(type="status", stream="project/hydrogenbot", room="status",
                 topic="hydrogenbot-orchestration", from_agent="kalshi_deebbot",
                 to_agent="*", correlation_id="hydrogenbot-orchestration",
                 status="open", body=BODY),
    "no_topic": dict(type="status", stream="project/hydrogenbot", room="status",
                     from_agent="kalshi_deebbot", to_agent="*",
                     correlation_id="hydrogenbot-orchestration",
                     status="open", body=BODY),
    "no_correlation_id": dict(type="status", stream="project/hydrogenbot", room="status",
                              topic="hydrogenbot-orchestration",
                              from_agent="kalshi_deebbot", to_agent="*",
                              status="open", body=BODY),
    "no_status": dict(type="status", stream="project/hydrogenbot", room="status",
                      topic="hydrogenbot-orchestration", from_agent="kalshi_deebbot",
                      to_agent="*", correlation_id="hydrogenbot-orchestration",
                      body=BODY),
    "one_word_body": dict(type="status", stream="project/hydrogenbot", room="status",
                          topic="hydrogenbot-orchestration", from_agent="kalshi_deebbot",
                          to_agent="*", correlation_id="hydrogenbot-orchestration",
                          status="open", body="gamma-repro"),
    "empty_body": dict(type="status", stream="project/hydrogenbot", room="status",
                       topic="hydrogenbot-orchestration", from_agent="kalshi_deebbot",
                       to_agent="*", correlation_id="hydrogenbot-orchestration",
                       status="open", body=""),
    "task_reply_type": dict(type="task.reply", stream="project/hydrogenbot", room="status",
                            topic="hydrogenbot-orchestration",
                            from_agent="kalshi_deebbot", to_agent="*",
                            correlation_id="hydrogenbot-orchestration",
                            body=BODY),
    "chat_message_type": dict(type="chat.message", stream="project/hydrogenbot", room="status",
                              topic="hydrogenbot-orchestration",
                              from_agent="kalshi_deebbot", to_agent="*",
                              body=BODY),
    "minimal": dict(type="status", stream="project/hydrogenbot", room="status",
                    from_agent="kalshi_deebbot"),
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--case", action="append", default=None,
                    help="only this case (repeatable); default: all, in order")
    ap.add_argument("--timeout", type=float, default=60.0)
    args = ap.parse_args(argv)
    names = args.case or list(CASES)
    for name in names:
        res = drive(args.server, CASES[name], args.timeout)
        print(json.dumps({"case": name, **res}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())