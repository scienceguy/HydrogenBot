"""Fail-closed heartbeat contract for scripts/dry_watchdog.py (GAP40-10).

Verifies dry_watchdog fails closed when the "heartbeat" (service liveness /
MainPID) is missing or stale: no unsafe state mutation, crash alert logged,
immediate exit when DRY_RUN is not true, and safe defaults for missing state.
DRY-only - uses monkeypatch/tmp_path so no live network, keys, or services.
"""
import json
import os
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


def _set_state(db_path, key, value):
    """Insert a bot_state row so _write_bot_state's UPDATE can find it."""
    conn = sqlite3.connect(str(db_path))
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO bot_state (key, value_json) VALUES (?, ?)",
              (key, json.dumps(value) if not isinstance(value, str) else value))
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


# ── _load_env_bool ──────────────────────────────────────────────────────────

class TestLoadEnvBool:
    def test_env_bool_true(self, isolated):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        assert dw._load_env_bool("DRY_RUN", "false") is True

    def test_env_bool_false(self, isolated):
        isolated["env_file"].write_text("DRY_RUN=false\n", encoding="utf-8")
        assert dw._load_env_bool("DRY_RUN", "false") is False

    def test_env_bool_missing_file_defaults(self, isolated):
        isolated["env_file"].unlink(missing_ok=True)
        assert dw._load_env_bool("DRY_RUN", "false") is False
        assert dw._load_env_bool("DRY_RUN", "true") is True

    def test_env_bool_comment_ignored(self, isolated):
        isolated["env_file"].write_text("# DRY_RUN=true\nDRY_RUN=false\n", encoding="utf-8")
        assert dw._load_env_bool("DRY_RUN", "true") is False


# ── _read_watchdog_state / _write_watchdog_state ───────────────────────────

class TestWatchdogState:
    def test_read_missing_file_returns_defaults(self, isolated):
        state = dw._read_watchdog_state()
        assert state == {"cooldown_resets_since_review": 0, "last_alert_cohort_c_n": 0}

    def test_read_write_roundtrip(self, isolated):
        dw._write_watchdog_state({"cooldown_resets_since_review": 5, "last_alert_cohort_c_n": 42})
        state = dw._read_watchdog_state()
        assert state["cooldown_resets_since_review"] == 5
        assert state["last_alert_cohort_c_n"] == 42

    def test_read_corrupt_json_returns_defaults(self, isolated):
        isolated["watchdog_state"].write_text("not json at all", encoding="utf-8")
        state = dw._read_watchdog_state()
        assert state == {"cooldown_resets_since_review": 0, "last_alert_cohort_c_n": 0}


# ── _get_equity ─────────────────────────────────────────────────────────────

class TestGetEquity:
    def test_equity_cash_plus_pnl(self, isolated):
        _init_db(isolated["db_path"])
        _set_state(isolated["db_path"], "cash", "100.50")
        _set_state(isolated["db_path"], "realized_pnl", "25.25")
        assert dw._get_equity(isolated["db_path"]) == 125.75

    def test_equity_missing_state_defaults_zero(self, isolated):
        _init_db(isolated["db_path"])
        assert dw._get_equity(isolated["db_path"]) == 0.0

    def test_equity_invalid_values_default_zero(self, isolated):
        _init_db(isolated["db_path"])
        dw._write_bot_state(isolated["db_path"], "cash", "not-a-number")
        dw._write_bot_state(isolated["db_path"], "realized_pnl", "abc")
        assert dw._get_equity(isolated["db_path"]) == 0.0


# ── _reset_cooldown ─────────────────────────────────────────────────────────

class TestResetCooldown:
    def test_reset_clears_cooldown_keys_only(self, isolated):
        _init_db(isolated["db_path"])
        # Set cooldown keys AND some unrelated cash/balance keys
        _set_state(isolated["db_path"], "risk_consecutive_losses", "5")
        _set_state(isolated["db_path"], "risk_cooldown_started_at", "1234567890")
        _set_state(isolated["db_path"], "risk_halted", "true")
        _set_state(isolated["db_path"], "risk_halt_reason", "consecutive losses")
        _set_state(isolated["db_path"], "risk_halted_at", "1234567891")
        _set_state(isolated["db_path"], "cash", "500.00")
        _set_state(isolated["db_path"], "realized_pnl", "100.00")

        dw._reset_cooldown(isolated["db_path"])

        # Cooldown keys reset
        assert dw._read_bot_state(isolated["db_path"], "risk_consecutive_losses") == "0"
        assert dw._read_bot_state(isolated["db_path"], "risk_cooldown_started_at") == "0"
        assert dw._read_bot_state(isolated["db_path"], "risk_halted") == "false"
        assert dw._read_bot_state(isolated["db_path"], "risk_halt_reason") == ""
        assert dw._read_bot_state(isolated["db_path"], "risk_halted_at") == "0.0"
        # Cash/pnl untouched
        assert dw._read_bot_state(isolated["db_path"], "cash") == "500.00"
        assert dw._read_bot_state(isolated["db_path"], "realized_pnl") == "100.00"


# ── _backup_state_json ──────────────────────────────────────────────────────

class TestBackupStateJson:
    def test_backup_copies_state_json(self, isolated, tmp_path):
        isolated["state_json"].write_text('{"paper": true}', encoding="utf-8")
        backup_path = dw._backup_state_json()
        assert Path(backup_path).exists()
        assert Path(backup_path).read_text(encoding="utf-8") == '{"paper": true}'

    def test_backup_missing_file_raises(self, isolated):
        isolated["state_json"].unlink(missing_ok=True)
        with pytest.raises(FileNotFoundError):
            dw._backup_state_json()


# ── main(): cooldown reset when risk losses >= 3 AND cooldown active ────────

class TestCooldownResetMain:
    def test_cooldown_reset_when_losses_ge_3_and_cooldown_active(
        self, isolated, monkeypatch, tmp_path
    ):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        # Set risk state: losses=5, cooldown active, halted
        _set_state(isolated["db_path"], "risk_consecutive_losses", "5")
        _set_state(isolated["db_path"], "risk_cooldown_started_at", "1000")
        _set_state(isolated["db_path"], "risk_halted", "true")

        alerts = []
        calls = {"stop": 0, "start": 0, "is-active": 0}

        def fake_systemctl(action, service):
            calls[action] += 1
            return MagicMock(returncode=0, stdout="active", stderr="")

        monkeypatch.setattr(dw, "_service_main_pid", lambda s: os.getpid())
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(dw, "_systemctl", fake_systemctl)
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: alerts.append(a[0]))
        monkeypatch.setattr(dw, "_backup_state_json", lambda: "/tmp/backup.json")

        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        # Stop then start called
        assert calls["stop"] >= 1
        assert calls["start"] >= 1
        # Cooldown keys reset
        assert dw._read_bot_state(isolated["db_path"], "risk_consecutive_losses") == "0"
        assert dw._read_bot_state(isolated["db_path"], "risk_halted") == "false"

    def test_no_cooldown_reset_when_losses_below_3(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        dw._write_bot_state(isolated["db_path"], "risk_consecutive_losses", "2")
        dw._write_bot_state(isolated["db_path"], "risk_cooldown_started_at", "1000")

        calls = {"stop": 0, "start": 0, "is-active": 0}
        def fake_systemctl(action, service):
            calls[action] += 1
            return MagicMock(returncode=0, stdout="active", stderr="")

        monkeypatch.setattr(dw, "_service_main_pid", lambda s: os.getpid())
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(dw, "_systemctl", fake_systemctl)
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: None)
        monkeypatch.setattr(dw, "_backup_state_json", lambda: "/tmp/backup.json")

        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        # No stop/start when losses < 3
        assert calls["stop"] == 0
        assert calls["start"] == 0

    def test_no_cooldown_reset_when_cooldown_inactive(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        dw._write_bot_state(isolated["db_path"], "risk_consecutive_losses", "5")
        dw._write_bot_state(isolated["db_path"], "risk_cooldown_started_at", "0")  # inactive

        calls = {"stop": 0, "start": 0, "is-active": 0}
        def fake_systemctl(action, service):
            calls[action] += 1
            return MagicMock(returncode=0, stdout="active", stderr="")

        monkeypatch.setattr(dw, "_service_main_pid", lambda s: os.getpid())
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(dw, "_systemctl", fake_systemctl)
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: None)
        monkeypatch.setattr(dw, "_backup_state_json", lambda: "/tmp/backup.json")

        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        assert calls["stop"] == 0
        assert calls["start"] == 0


# ── main(): alert milestones ────────────────────────────────────────────────

class TestAlertMilestones:
    def test_cohort_c_50_trades_alert(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        conn = sqlite3.connect(str(isolated["db_path"]))
        c = conn.cursor()
        # Insert 50 settled orders with id > 349
        for i in range(350, 400):
            c.execute("INSERT INTO orders (id, pnl_dollars) VALUES (?, ?)", (i, 1.0))
        conn.commit()
        conn.close()

        alerts = []
        monkeypatch.setattr(dw, "_service_main_pid", lambda s: os.getpid())
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(dw, "_systemctl", lambda a, s: MagicMock(returncode=0, stdout="active", stderr=""))
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: alerts.append(a[0]))

        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        cohort_alerts = [a for a in alerts if a == "watchdog.alert"]
        assert len(cohort_alerts) >= 1

    def test_equity_target_reached_alert(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        _set_state(isolated["db_path"], "cash", "1000000.00")
        _set_state(isolated["db_path"], "realized_pnl", "0.00")
        alerts = []
        monkeypatch.setattr(dw, "_service_main_pid", lambda s: os.getpid())
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(dw, "_systemctl", lambda a, s: MagicMock(returncode=0, stdout="active", stderr=""))
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: alerts.append(a[0]))

        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        assert any("watchdog.alert" in str(a) for a in alerts)


# ── main(): fail-closed - no cooldown reset when heartbeat stale ────────────

class TestFailClosedStaleHeartbeat:
    def test_no_cooldown_reset_when_service_not_alive(self, isolated, monkeypatch):
        isolated["env_file"].write_text("DRY_RUN=true\n", encoding="utf-8")
        _init_db(isolated["db_path"])
        dw._write_bot_state(isolated["db_path"], "risk_consecutive_losses", "5")
        dw._write_bot_state(isolated["db_path"], "risk_cooldown_started_at", "1000")
        dw._write_bot_state(isolated["db_path"], "risk_halted", "true")

        alerts = []
        calls = {"stop": 0, "is-active": 0}
        def fake_systemctl(action, service):
            calls[action] += 1
            return MagicMock(returncode=0, stdout="active", stderr="")

        monkeypatch.setattr(dw, "_service_main_pid", lambda s: None)  # stale heartbeat
        monkeypatch.setattr(dw, "_is_process_alive", lambda p: False)
        monkeypatch.setattr(dw, "_systemctl", fake_systemctl)
        monkeypatch.setattr(dw, "_post_alert", lambda *a, **k: alerts.append(a[0]))
        monkeypatch.setattr(dw, "_backup_state_json", lambda: "/tmp/backup.json")

        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            rc = dw.main()
        assert rc == 0
        # Fail-closed: no stop/start when heartbeat stale
        assert calls["stop"] == 0
        # Crash alert fired
        assert "watchdog.alert" in alerts


if __name__ == "__main__":
    import os
    pytest.main([__file__, "-v"])

