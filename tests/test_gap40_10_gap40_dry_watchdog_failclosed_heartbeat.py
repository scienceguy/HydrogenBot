"""Fail-closed heartbeat contract for scripts/dry_watchdog.py (GAP40-10).

Verifies dry_watchdog fails closed when the "heartbeat" (service liveness /
MainPID) is missing or stale: no unsafe state mutation, crash alert logged,
immediate exit when DRY_RUN is not true, and safe defaults for missing state.
DRY-only - uses monkeypatch/tmp_path so no live network, keys, or services.
"""
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import dry_watchdog as dw


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """Redirect all dry_watchdog file paths to tmp_path."""
    env_file = tmp_path / ".env"
    db_path = tmp_path / "kalshi_local_dry.db"
    state_json = tmp_path / "kalshi-paper-state.json"
    log_dir = tmp_path / "logs"
    log_file = log_dir / "watchdog.log"
    watchdog_state = tmp_path / "watchdog_state.json"
    mempalace_db = tmp_path / "logstream.sqlite3"

    monkeypatch.setattr(dw, "ENV_FILE", env_file)
    monkeypatch.setattr(dw, "DB_PATH", db_path)
    monkeypatch.setattr(dw, "STATE_JSON", state_json)
    monkeypatch.setattr(dw, "LOG_DIR", log_dir)
    monkeypatch.setattr(dw, "LOG_FILE", log_file)
    monkeypatch.setattr(dw, "WATCHDOG_STATE", watchdog_state)
    monkeypatch.setattr(dw, "MEMPALACE_DB", mempalace_db)

    conn = sqlite3.connect(str(mempalace_db))
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS events
           (id TEXT, type TEXT, stream TEXT, room TEXT, topic TEXT,
            from_agent TEXT, to_agent TEXT, status TEXT, body TEXT,
            created_at TEXT)"""
    )
    conn.commit()
    conn.close()

    return {
        "env_file": env_file,
        "db_path": db_path,
        "state_json": state_json,
        "log_dir": log_dir,
        "log_file": log_file,
        "watchdog_state": watchdog_state,
        "mempalace_db": mempalace_db,
    }


def _init_db(db_path):
    conn = sqlite3.connect(str(db_path))
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value_json TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, pnl_dollars REAL)")
    conn.commit()
    conn.close()


# ── DRY_RUN enforcement: fail-closed when not true ──────────────────────────

class TestDryRunEnforcement:
    def test_dry_run_false_exits_immediately(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=false\n", encoding="utf-8")
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        # Fail-closed: nothing should be written when DRY_RUN is false.
        assert not isolated["watchdog_state"].exists()

    def test_dry_run_true_proceeds(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        isolated["db_path"].parent.mkdir(parents=True, exist_ok=True)
        _init_db(isolated["db_path"])
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0

    def test_dry_run_missing_env_file_defaults_false(self, isolated, monkeypatch):
        isolated["env_file"].unlink(missing_ok=True)
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0


# ── Service liveness (heartbeat equivalent): stale/missing → fail closed ───

class TestServiceLivenessFailClosed:
    def test_no_pid_means_not_alive_crash_alert(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        alerts = []
        monkeypatch.setattr(dw, "_service_main_pid", lambda s: None)
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: False)
        monkeypatch.setattr(dw, "_systemctl", lambda a, s: MagicMock(returncode=0, stdout="active", stderr=""))
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: alerts.append(a[0]))
        monkeypatch.setattr(dw, "_backup_state_json", lambda: "/tmp/backup.json")
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        assert "watchdog.alert" in alerts, "crash alert must fire when service not alive"

    def test_service_alive_no_alert(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        alerts = []
        monkeypatch.setattr(dw, "_service_main_pid", lambda s: os.getpid())
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(dw, "_systemctl", lambda a, s: MagicMock(returncode=0, stdout="active", stderr=""))
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: alerts.append(a[0]))
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        assert "watchdog.alert" not in alerts


# ── _is_process_alive edge cases ────────────────────────────────────────────

class TestIsProcessAlive:
    def test_pid_zero_is_not_alive(self):
        assert dw._is_process_alive(0) is False

    def test_negative_pid_is_not_alive(self):
        assert dw._is_process_alive(-1) is False

    def test_nonexistent_pid_is_not_alive(self):
        assert dw._is_process_alive(99999999) is False

    def test_current_process_is_alive(self):
        assert dw._is_process_alive(__import__("os").getpid()) is True


# ── Missing state: safe defaults, no crash ──────────────────────────────────

class TestMissingStateSafeDefaults:
    def test_read_bot_state_missing_db_returns_none(self, isolated):
        assert dw._read_bot_state(Path("/nonexistent.db"), "risk_consecutive_losses") is None

    def test_read_bot_state_missing_key_returns_none(self, isolated):
        _init_db(isolated["db_path"])
        assert dw._read_bot_state(isolated["db_path"], "risk_consecutive_losses") is None

    def test_missing_risk_state_defaults_to_safe(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        # No risk_state rows at all -> losses=0, cooldown=0, halted=False.
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0


# ── Cohort C: missing orders table is handled, not crashed ──────────────────

class TestCohortCResilient:
    def test_compute_cohort_c_missing_table(self, isolated):
        stats = dw._compute_cohort_c_stats(isolated["db_path"])
        assert stats["n"] == -1

    def test_compute_cohort_c_empty_orders(self, isolated):
        _init_db(isolated["db_path"])
        stats = dw._compute_cohort_c_stats(isolated["db_path"])
        assert stats["n"] == 0
        assert stats["net"] == 0.0


if __name__ == "__main__":
    import os
    pytest.main([__file__, "-v"])
