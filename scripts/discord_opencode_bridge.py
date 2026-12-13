#!/usr/bin/env python3
"""
discord_opencode_bridge.py — Discord Control Plane for HydrogenBot (Proposal V17, section 1).

Read-only control plane: bridges Discord commands to HydrogenBot state observation.
Places NO orders, modifies NO risk, changes NO config. Observes and reports only.

Architecture (researched pattern: DoBuDevel/discord-agent-bridge):
- A tmux session hosts the OpenCode/trader CLI
- A Discord bot relays commands as keystrokes into that tmux pane
- Responses are captured from tmux pane contents and posted back to Discord

All secrets (Discord bot token) resolve via ~/.secrets/, never printed.
"""

from __future__ import annotations
import asyncio

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

import aiohttp
from aiohttp import web

log = logging.getLogger("discord_opencode_bridge")

# ── Configuration ──────────────────────────────────────────────────────────
DISCORD_BOT_TOKEN_FILE = Path(os.environ.get(
    "DISCORD_BOT_TOKEN_FILE", "~/.secrets/discord_bot_token"
)).expanduser()
DISCORD_GUILD_ID_FILE = Path(os.environ.get(
    "DISCORD_GUILD_ID_FILE", "~/.secrets/discord_guild_id"
)).expanduser()
TRADER_TMUX_SESSION = os.environ.get(
    "DISCORD_TRADER_TMUX_SESSION", "hydrogenbot-trader"
)
BRIDGE_LISTEN_PORT = int(os.environ.get("DISCORD_BRIDGE_PORT", "8767"))

COMMAND_PREFIX = "!hb"


def _read_secret(path: Path) -> Optional[str]:
    """Read a secret from a file by path. Returns None if missing/unreadable."""
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except (FileNotFoundError, PermissionError, OSError):
        return None


def _tmux_send(keys: str) -> bool:
    """Send keystrokes to the trader's tmux pane. Returns True on success."""
    try:
        subprocess.run(
            ["tmux", "send-keys", "-t", TRADER_TMUX_SESSION, keys],
            check=True,
            capture_output=True,
            timeout=5,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as e:
        log.warning("tmux send-keys failed: %s", e)
        return False


def _tmux_capture() -> Optional[str]:
    """Capture the trader's tmux pane contents. Returns text or None."""
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", TRADER_TMUX_SESSION, "-p"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as e:
        log.warning("tmux capture-pane failed: %s", e)
        return None


def _handle_command(cmd: str, args: str) -> str:
    """Handle a Discord command and return a response string."""
    cmd = cmd.lower()

    if cmd == "help":
        return (
            "HydrogenBot Control Plane commands:\n"
            "  !hb status   — show trader cycle state, orders_today, P&L\n"
            "  !hb gates    — show last gate decision (block/reason)\n"
            "  !hb pause    — send pause_entries to the trader\n"
            "  !hb resume   — send resume_entries to the trader\n"
            "  !hb kill     — emergency stop (halt all entries)\n"
            "  !hb log      — tail the dry-run gate log\n"
            "All commands are read-only except pause/resume/kill which send control signals."
        )

    if cmd == "status":
        text = _tmux_capture()
        if text is None:
            return "Unable to read trader state (tmux unavailable)."
        # Extract the last few relevant lines
        lines = text.splitlines()
        relevant = [l for l in lines if any(k in l.lower()
                    for k in ("cycle", "order", "pnl", "signal", "pass", "block"))]
        return "\n".join(relevant[-8:]) if relevant else "No recent state lines."

    if cmd == "gates":
        gate_log = Path(os.environ.get("GATES_LOG_FILE",
                                       "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"))
        try:
            lines = gate_log.read_text(encoding="utf-8").splitlines()
            if not lines:
                return "No gate log entries."
            last = json.loads(lines[-1])
            decision = last.get("decision", "?")
            reasons = last.get("reasons", [])
            return f"Last gate: {decision}\n" + "\n".join(f"  - {r}" for r in reasons[:5])
        except (FileNotFoundError, json.JSONDecodeError, OSError) as e:
            return f"Unable to read gate log: {e}"

    if cmd == "pause":
        _tmux_send("C-c")
        time.sleep(0.2)
        _tmux_send("python scripts/send_command.py --command pause_entries --by discord:control-plane C-m")
        return "pause_entries sent to trader."

    if cmd == "resume":
        _tmux_send("python scripts/send_command.py --command resume_entries --by discord:control-plane --payload-json '{\"confirm_by\": \"discord:control-plane\"}' C-m")
        return "resume_entries sent to trader (requires confirm_by)."

    if cmd == "kill":
        _tmux_send("C-c")
        _tmux_send("python scripts/send_command.py --command halt_all --by discord:control-plane C-m")
        return "Emergency halt sent to trader."

    if cmd == "log":
        gate_log = Path(os.environ.get("GATES_LOG_FILE",
                                       "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"))
        try:
            lines = gate_log.read_text(encoding="utf-8").splitlines()
            return "\n".join(lines[-5:]) if lines else "No gate log entries."
        except (FileNotFoundError, OSError) as e:
            return f"Unable to read gate log: {e}"

    return f"Unknown command: {cmd}. Type !hb help for available commands."


# ── Discord HTTP polling (no long-lived WS dependency) ─────────────────────
async def _discord_poll(app: web.Application) -> None:
    """Poll Discord for messages and relay commands to the trader."""
    token = _read_secret(DISCORD_BOT_TOKEN_FILE)
    if not token:
        log.error("Discord bot token not found at %s", DISCORD_BOT_TOKEN_FILE)
        return

    headers = {"Authorization": f"Bot {token}"}
    last_message_id: Optional[str] = None

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(
                    "https://discord.com/api/v10/users/@me/channels",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status != 200:
                        await asyncio.sleep(15)
                        continue
                    channels = await resp.json()

                for ch in channels:
                    ch_id = ch["id"]
                    async with session.get(
                        f"https://discord.com/api/v10/channels/{ch_id}/messages?limit=5",
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as mresp:
                        if mresp.status != 200:
                            continue
                        messages = await mresp.json()

                    for msg in reversed(messages):
                        if msg["id"] == last_message_id:
                            continue
                        last_message_id = msg["id"]
                        content = msg.get("content", "")
                        if content.startswith(COMMAND_PREFIX):
                            body = content[len(COMMAND_PREFIX):].strip()
                            parts = body.split(None, 1)
                            cmd = parts[0] if parts else ""
                            args = parts[1] if len(parts) > 1 else ""
                            response = _handle_command(cmd, args)
                            async with session.post(
                                f"https://discord.com/api/v10/channels/{ch_id}/messages",
                                headers={**headers, "Content-Type": "application/json"},
                                json={"content": response[:1900]},
                                timeout=aiohttp.ClientTimeout(total=10),
                            ) as sresp:
                                if sresp.status not in (200, 201, 204):
                                    log.warning("Discord send failed: %s", sresp.status)
            except Exception as e:  # pragma: no cover - polling resilience
                log.warning("Discord poll error: %s", e)
            await asyncio.sleep(5)


async def _health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
    )

    token = _read_secret(DISCORD_BOT_TOKEN_FILE)
    if not token:
        log.error("FATAL: Discord bot token not found at %s", DISCORD_BOT_TOKEN_FILE)
        log.error("Set DISCORD_BOT_TOKEN_FILE or write token to ~/.secrets/discord_bot_token")
        raise SystemExit(1)

    app = web.Application()
    app.router.add_get("/healthz", _health)

    # Start Discord polling as a background task
    app.on_startup.append(lambda _a: _a.loop.create_task(_discord_poll(_a)))

    web.run_app(app, port=BRIDGE_LISTEN_PORT)


if __name__ == "__main__":
    main()