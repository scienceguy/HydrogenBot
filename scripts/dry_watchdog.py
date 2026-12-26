#!/usr/bin/env python3
"""
scripts/dry_watchdog.py — Deterministic dry-run watchdog for HydrogenBot.

Runs every 5 minutes via systemd timer. Zero LLM tokens, zero auto-continues.

Responsibilities:
1. Enforce DRY_RUN=true — exit immediately if not true.
2. Check Kalshi (PID 2261951 / hydrogenbot-kalshi-dry.service) and
   Poly US (PID 986760 / hydrogenbot-poly-us-dry.service) are alive.
3. Read risk_consecutive_losses, risk_cooldown_started_at, risk_halted from
   /var/lib/hydrogenbot/kalshi_local_dry.db.
4. When risk_consecutive_losses >= 3 AND cooldown active:
   - Backup state JSON
   - Stop Kalshi in foreground
   - Reset ONLY cooldown keys (NEVER cash/balance/ledger/order history)
   - Restart Kalshi in foreground (NO &)
   - Increment cooldown_resets_since_review counter
5. Compute Cohort C stats (orders.id > 349) and append one line to
   /var/lib/hydrogenbot/logs/watchdog.log
6. Post alert events to mempalace logstream ONLY on milestones:
   - Every 3rd cooldown reset (Diagnose & Adapt trigger)
   - n >= 50 settled trades in Cohort C
   - Crash/restart failure
   - equity >= $1,000,000
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = REPO_ROOT / ".env"
DB_PATH = Path("/var/lib/hydrogenbot/kalshi_local_dry.db")
STATE_JSON = Path("/var/lib/hydrogenbot/kalshi-paper-state.json")
LOG_DIR = Path("/var/lib/hydrogenbot/logs")
LOG_FILE = LOG_DIR / "watchdog.log"
WATCHDOG_STATE = Path("/var/lib/hydrogenbot/watchdog_state.json")
MEMPALACE_DB = Path("/var/lib/superbot/mempalace/logstream.sqlite3")

KALSHI_SERVICE = "hydrogenbot-kalshi-dry.service"
POLY_SERVICE = "hydrogenbot-poly-us-dry.service"

COHORT_C_START_ID = 349

KALSHI_PID = 2261951
POLY_PID = 986760


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_env_bool(key: str, default: str = "false") -> bool:
    """Read a boolean from .env without printing secrets."""
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k = k.strip()
                v = v.split("#", 1)[0].strip()
                if k == key:
                    return v.lower() in ("true", "1", "yes")
    except FileNotFoundError:
        pass
    return default.lower() in ("true", "1", "yes")


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a command without a shell (no backticks, no shell=True)."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def _systemctl(action: str, service: str) -> subprocess.CompletedProcess:
    return _run(["sudo", "-n", "systemctl", action, service])


def _is_process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # process exists but we can't signal it
    except Exception:
        return False


def _read_bot_state(db_path: Path, key: str):
    try:
        conn = sqlite3.connect(str(db_path))
        c = conn.cursor()
        row = c.execute("SELECT value_json FROM bot_state WHERE key = ?", (key,)).fetchone()
        conn.close()
        if row is None:
            return None
        return row[0]
    except Exception:
        return None


def _write_bot_state(db_path: Path, key: str, value) -> None:
    """Write a single bot_state key. Never touches cash/balance/ledger."""
    raw = json.dumps(value) if not isinstance(value, str) else value
    conn = sqlite3.connect(str(db_path))
    c = conn.cursor()
    c.execute("UPDATE bot_state SET value_json = ? WHERE key = ?", (raw, key))
    conn.commit()
    conn.close()


def _read_watchdog_state() -> dict:
    try:
        with open(WATCHDOG_STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"cooldown_resets_since_review": 0, "last_alert_cohort_c_n": 0}


def _write_watchdog_state(state: dict) -> None:
    WATCHDOG_STATE.parent.mkdir(parents=True, exist_ok=True)
    with open(WATCHDOG_STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def _append_log(line: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{_utc_now()} {line}\n")


def _post_alert(event_type: str, body: dict) -> None:
    """Post an alert event to the canonical mempalace logstream DB."""
    try:
        conn = sqlite3.connect(str(MEMPALACE_DB))
        c = conn.cursor()
        c.execute(
            """INSERT INTO events
               (id, type, stream, room, topic, from_agent, to_agent, status, body, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                f"evt_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{os.getpid():x}",
                event_type,
                "project/opencode-mesh",
                "coordination",
                "dry-watchdog",
                "dry_watchdog",
                "Orchestrator",
                "applied",
                json.dumps(body),
                _utc_now(),
            ),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        _append_log(f"ALERT_POST_FAILED type={event_type} error={e}")


def _compute_cohort_c_stats(db_path: Path) -> dict:
    """Compute Cohort C stats: orders.id > 349."""
    try:
        conn = sqlite3.connect(str(db_path))
        c = conn.cursor()
        row = c.execute(
            """SELECT COUNT(*),
                      SUM(CASE WHEN pnl_dollars > 0 THEN 1 ELSE 0 END),
                      SUM(CASE WHEN pnl_dollars < 0 THEN 1 ELSE 0 END),
                      SUM(pnl_dollars)
               FROM orders WHERE id > ? AND pnl_dollars IS NOT NULL""",
            (COHORT_C_START_ID,),
        ).fetchone()
        n, wins, losses, net = row
        if n is None or n == 0:
            return {"n": 0, "wins": 0, "losses": 0, "net": 0.0, "pf": "N/A", "wr": 0.0}
        gp = c.execute(
            "SELECT COALESCE(SUM(pnl_dollars),0) FROM orders WHERE id > ? AND pnl_dollars IS NOT NULL AND pnl_dollars > 0",
            (COHORT_C_START_ID,),
        ).fetchone()[0] or 0
        gl = c.execute(
            "SELECT COALESCE(SUM(ABS(pnl_dollars)),0) FROM orders WHERE id > ? AND pnl_dollars IS NOT NULL AND pnl_dollars < 0",
            (COHORT_C_START_ID,),
        ).fetchone()[0] or 0
        pf = 0.0 if gp == 0 and gl > 0 else ("inf" if gl == 0 and gp > 0 else round(gp / gl, 2))
        conn.close()
        return {
            "n": n or 0,
            "wins": wins or 0,
            "losses": losses or 0,
            "net": round(net or 0.0, 2),
            "pf": pf,
            "wr": round((wins or 0) / n * 100, 1) if n else 0.0,
        }
    except Exception as e:
        return {"n": -1, "wins": -1, "losses": -1, "net": -1.0, "pf": f"error:{e}", "wr": -1.0}


def _get_equity(db_path: Path) -> float:
    """Read equity (cash + realized_pnl) from bot_state."""
    cash_raw = _read_bot_state(db_path, "cash")
    pnl_raw = _read_bot_state(db_path, "realized_pnl")
    try:
        cash = float(cash_raw) if cash_raw is not None else 0.0
    except (ValueError, TypeError):
        cash = 0.0
    try:
        pnl = float(pnl_raw) if pnl_raw is not None else 0.0
    except (ValueError, TypeError):
        pnl = 0.0
    return cash + pnl


def _reset_cooldown(db_path: Path) -> None:
    """Reset ONLY cooldown keys. Never touches cash/balance/ledger/order history."""
    # Reset the authoritative risk_state JSON blob
    new_risk_state = json.dumps(
        {
            "consecutive_losses": 0,
            "cooldown_started_at": 0,
            "daily_pnl_reset_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "halted": False,
            "halt_reason": "",
            "halted_at": 0.0,
        }
    )
    _write_bot_state(db_path, "risk_state", new_risk_state)
    # Reset denormalized keys
    _write_bot_state(db_path, "risk_consecutive_losses", 0)
    _write_bot_state(db_path, "risk_cooldown_started_at", 0)
    _write_bot_state(db_path, "risk_halted", False)
    _write_bot_state(db_path, "risk_halt_reason", "")
    _write_bot_state(db_path, "risk_halted_at", 0.0)


def _backup_state_json() -> str:
    """Backup kalshi-paper-state.json. Returns backup path."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = Path(f"/tmp/opencode/kalshi-paper-state-backup-watchdog-{ts}.json")
    shutil.copy2(str(STATE_JSON), str(backup_path))
    return str(backup_path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Deterministic dry-run watchdog for HydrogenBot.")
    ap.add_argument("--dry-run-check", action="store_true",
                    help="Read-only mode: log stats only, no restarts or resets.")
    args = ap.parse_args()
    read_only = args.dry_run_check

    # Strictly enforce DRY_RUN=true — exit immediately if not true.
    if not _load_env_bool("DRY_RUN", "false"):
        print("DRY_RUN is not true — watchdog exiting without acting.", file=sys.stderr)
        return 0

    wd_state = _read_watchdog_state()
    resets = wd_state.get("cooldown_resets_since_review", 0)
    last_alert_n = wd_state.get("last_alert_cohort_c_n", 0)

    # Check processes
    kalshi_alive = _is_process_alive(KALSHI_PID)
    poly_alive = _is_process_alive(POLY_PID)

    # Check systemd units
    kalshi_svc = _systemctl("is-active", KALSHI_SERVICE)
    poly_svc = _systemctl("is-active", POLY_SERVICE)

    crash_alert = False
    if not kalshi_alive or kalshi_svc.returncode != 0:
        _append_log(f"CRASH_ALERT kalshi_alive={kalshi_alive} svc_rc={kalshi_svc.returncode}")
        crash_alert = True
    if not poly_alive or poly_svc.returncode != 0:
        _append_log(f"CRASH_ALERT poly_alive={poly_alive} svc_rc={poly_svc.returncode}")
        crash_alert = True

    # Read risk state
    risk_losses_raw = _read_bot_state(DB_PATH, "risk_consecutive_losses")
    risk_cooldown_raw = _read_bot_state(DB_PATH, "risk_cooldown_started_at")
    risk_halted_raw = _read_bot_state(DB_PATH, "risk_halted")

    try:
        risk_losses = int(risk_losses_raw) if risk_losses_raw is not None else 0
    except (ValueError, TypeError):
        risk_losses = 0
    try:
        risk_cooldown = float(risk_cooldown_raw) if risk_cooldown_raw is not None else 0.0
    except (ValueError, TypeError):
        risk_cooldown = 0.0
    risk_halted = str(risk_halted_raw).lower() == "true" if risk_halted_raw is not None else False

    # Cohort C stats
    cohort = _compute_cohort_c_stats(DB_PATH)
    equity = _get_equity(DB_PATH)

    # Log one concise line
    log_line = (
        f"kalshi_pid={KALSHI_PID} alive={kalshi_alive} "
        f"poly_pid={POLY_PID} alive={poly_alive} "
        f"risk_losses={risk_losses} cooldown={risk_cooldown} halted={risk_halted} "
        f"cohort_c_n={cohort['n']} W/L={cohort['wins']}/{cohort['losses']} "
        f"Net=${cohort['net']:.2f} PF={cohort['pf']} WR={cohort['wr']}% "
        f"equity=${equity:.2f}"
    )
    _append_log(log_line)

    # Cooldown reset: risk_consecutive_losses >= 3 AND cooldown active
    # (read-only mode skips this entirely)
    cooldown_reset = False
    if not read_only and risk_losses >= 3 and risk_cooldown > 0:
        backup_path = _backup_state_json()
        stop_result = _systemctl("stop", KALSHI_SERVICE)
        if stop_result.returncode != 0:
            _append_log(f"COOLDOWN_RESET_FAILED stop_rc={stop_result.returncode}")
        else:
            _reset_cooldown(DB_PATH)
            # Verify reset
            verify_losses = _read_bot_state(DB_PATH, "risk_consecutive_losses")
            verify_cooldown = _read_bot_state(DB_PATH, "risk_cooldown_started_at")
            verify_halted = _read_bot_state(DB_PATH, "risk_halted")
            start_result = _systemctl("start", KALSHI_SERVICE)
            if start_result.returncode == 0:
                resets += 1
                cooldown_reset = True
                wd_state["cooldown_resets_since_review"] = resets
                _write_watchdog_state(wd_state)
                _append_log(
                    f"COOLDOWN_RESET losses={risk_losses} cooldown={risk_cooldown} "
                    f"backup={backup_path} resets={resets} "
                    f"verify_losses={verify_losses} verify_cooldown={verify_cooldown} "
                    f"verify_halted={verify_halted}"
                )
            else:
                _append_log(f"COOLDOWN_RESET_FAILED start_rc={start_result.returncode}")
                crash_alert = True

    # Alert on milestones
    alert_body = {
        "watchdog": "dry_watchdog",
        "timestamp": _utc_now(),
        "kalshi_pid": KALSHI_PID,
        "poly_pid": POLY_PID,
        "cohort_c": cohort,
        "equity": round(equity, 2),
    }

    # Every 3rd cooldown reset (Diagnose & Adapt trigger)
    if cooldown_reset and resets % 3 == 0:
        alert_body["milestone"] = "cooldown_reset_diagnose_adapt"
        alert_body["resets"] = resets
        _post_alert("watchdog.alert", alert_body)

    # n >= 50 settled trades in Cohort C (only alert once at the threshold)
    if cohort["n"] >= 50 and cohort["n"] != last_alert_n:
        alert_body["milestone"] = "cohort_c_50_trades"
        alert_body["cohort_c_n"] = cohort["n"]
        _post_alert("watchdog.alert", alert_body)
        wd_state["last_alert_cohort_c_n"] = cohort["n"]
        _write_watchdog_state(wd_state)

    # Crash/restart failure
    if crash_alert:
        alert_body["milestone"] = "crash_or_restart_failure"
        alert_body["kalshi_alive"] = kalshi_alive
        alert_body["poly_alive"] = poly_alive
        _post_alert("watchdog.alert", alert_body)

    # Equity >= $1,000,000
    if equity >= 1_000_000:
        alert_body["milestone"] = "equity_target_reached"
        alert_body["equity"] = round(equity, 2)
        _post_alert("watchdog.alert", alert_body)

    return 0


if __name__ == "__main__":
    sys.exit(main())
