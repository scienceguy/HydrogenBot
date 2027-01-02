#!/usr/bin/env python3
"""GAP105-18 second-pass edge audit for scripts/dry_watchdog.py.

Already pinned by the existing suites (NOT duplicated here): _load_env_bool
variants/defaults, _is_process_alive (pid<=0, ProcessLookupError,
PermissionError, generic OSError), _read/_write_bot_state round-trips,
_read/_write_watchdog_state missing/corrupt defaults, _compute_cohort_c_stats
empty / orders / id<=349 / NULL pnl / pf=inf / missing table, _get_equity
zero / non-numeric / negative, _reset_cooldown cash/balance/ledger
preservation and the risk_state blob's three keys, and main() DRY_RUN
enforcement, read-only mode, cooldown reset and no-reset paths, the cohort-50
and equity alerts, and stale-heartbeat fail-closed.

Gaps filled here (each probe-verified against the current source before
writing):

  * _post_alert itself (no existing test calls it): the success row's exact
    fields/id format, and the failure path (missing events table or an
    unopenable DB) that must log ALERT_POST_FAILED instead of raising;
  * _compute_cohort_c_stats with orders but ALL-zero pnl_dollars: currently a
    ZeroDivisionError is swallowed into an "error:" dict (n=-1) instead of
    n=k, wins=0, losses=0, net=0.0, pf="N/A", wr=0.0;
  * _read_watchdog_state on valid JSON that is not a dict: returns the
    non-dict, violating the -> dict contract and crashing main() on .get;
  * _reset_cooldown when bot_state is missing denormalized cooldown keys:
    UPDATE leaves them absent, so the post-reset state is not consistent;
  * main() when the state backup source is missing during a cooldown reset:
    FileNotFoundError escapes main() instead of logging and continuing;
  * main() end-to-end: the every-3rd-reset counter alerts only on the 3rd
    reset, and the cohort-50 alert fires once (last_alert_cohort_c_n dedupe)
    across repeated runs.

DRY-only, ASCII, no production source edits, pure/mocked fixtures.
"""

import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import dry_watchdog as dw  # noqa: E402


def _make_db(path, orders=(), state=None):
    conn = sqlite3.connect(str(path))
    # Mirror the production schema: key is the primary key, so re-seeding
    # replaces the row instead of creating a duplicate that _read_bot_state
    # would then shadow (a duplicate makes the read return the stale row).
    conn.execute("CREATE TABLE bot_state (key TEXT PRIMARY KEY, value_json TEXT)")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, pnl_dollars REAL)")
    for k, v in (state or {}).items():
        conn.execute("INSERT INTO bot_state VALUES (?, ?)",
                     (k, v if isinstance(v, str) else json.dumps(v)))
    conn.executemany("INSERT INTO orders VALUES (?, ?)", orders)
    conn.commit()
    conn.close()


def _seed(db, mapping):
    conn = sqlite3.connect(str(db))
    for k, v in mapping.items():
        conn.execute(
            "INSERT OR REPLACE INTO bot_state (key, value_json) VALUES (?, ?)",
            (k, v if isinstance(v, str) else json.dumps(v)))
    conn.commit()
    conn.close()


def _make_events_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE events (id TEXT, type TEXT, stream TEXT, room TEXT, "
        "topic TEXT, from_agent TEXT, to_agent TEXT, status TEXT, body TEXT, "
        "created_at TEXT)")
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated .env / DB / watchdog state / log paths; no real /var/lib writes."""
    env_file = tmp_path / ".env"
    env_file.write_text("DRY_RUN=true\n", encoding="utf-8")
    db = tmp_path / "kalshi_local_dry.db"
    _make_db(db)
    wd = tmp_path / "watchdog_state.json"
    log_file = tmp_path / "logs" / "watchdog.log"
    monkeypatch.setattr(dw, "ENV_FILE", env_file)
    monkeypatch.setattr(dw, "DB_PATH", db)
    monkeypatch.setattr(dw, "WATCHDOG_STATE", wd)
    monkeypatch.setattr(dw, "LOG_DIR", log_file.parent)
    monkeypatch.setattr(dw, "LOG_FILE", log_file)
    return type("Env", (), {"tmp": tmp_path, "db": db, "wd": wd,
                           "log_file": log_file, "env": env_file})()


def _mock_services(monkeypatch, alive=True):
    monkeypatch.setattr(dw, "_is_process_alive", lambda pid: alive)
    monkeypatch.setattr(
        dw, "_systemctl",
        lambda action, svc: MagicMock(returncode=0, stdout="active", stderr=""))


# --- _post_alert -----------------------------------------------------------

def test_post_alert_writes_exact_event_row(env, monkeypatch):
    """The logstream row carries the documented fields, id format and status."""
    mp_db = env.tmp / "mp.sqlite3"
    _make_events_db(mp_db)
    monkeypatch.setattr(dw, "MEMPALACE_DB", mp_db)
    logged = []
    monkeypatch.setattr(dw, "_append_log", lambda line: logged.append(line))

    assert dw._post_alert("watchdog.alert", {"k": "v"}) is None

    conn = sqlite3.connect(str(mp_db))
    row = conn.execute(
        "SELECT id, type, stream, room, topic, from_agent, to_agent, status, "
        "body, created_at FROM events").fetchone()
    conn.close()
    assert row is not None
    assert re.fullmatch(r"evt_\d{8}T\d{6}Z_[0-9a-f]+", row[0])
    assert row[1] == "watchdog.alert"
    assert row[2] == "project/opencode-mesh"
    assert row[3] == "coordination"
    assert row[4] == "dry-watchdog"
    assert row[5] == "dry_watchdog"
    assert row[6] == "Orchestrator"
    assert row[7] == "applied"
    assert json.loads(row[8]) == {"k": "v"}
    datetime.strptime(row[9], "%Y-%m-%dT%H:%M:%SZ")
    assert logged == []  # success path must not log a failure


@pytest.mark.parametrize("target", ["no_table", "missing_dir"])
def test_post_alert_failure_logs_and_does_not_raise(env, monkeypatch, target):
    """A broken logstream must degrade to ALERT_POST_FAILED, not propagate."""
    if target == "no_table":
        mp_db = env.tmp / "noevents.sqlite3"
        sqlite3.connect(str(mp_db)).close()
    else:
        mp_db = env.tmp / "no_such_dir" / "mp.sqlite3"
    monkeypatch.setattr(dw, "MEMPALACE_DB", mp_db)
    logged = []
    monkeypatch.setattr(dw, "_append_log", lambda line: logged.append(line))

    assert dw._post_alert("watchdog.alert", {"a": 1}) is None
    assert len(logged) == 1
    assert logged[0].startswith("ALERT_POST_FAILED type=watchdog.alert")


# --- _compute_cohort_c_stats: all-zero cohort ------------------------------

@pytest.mark.xfail(
    strict=True,
    reason="cohort with orders but all-zero pnl_dollars raises ZeroDivisionError, "
           "swallowed into an 'error:' dict (n=-1), instead of reporting "
           "n=k, wins=0, losses=0, net=0.0, pf='N/A', wr=0.0")
def test_cohort_all_zero_pnl_is_not_an_error(tmp_path):
    db = tmp_path / "zero.db"
    _make_db(db, [(350, 0.0), (351, 0.0)])
    stats = dw._compute_cohort_c_stats(db)
    assert stats["n"] == 2
    assert stats["wins"] == 0 and stats["losses"] == 0
    assert stats["net"] == 0.0
    assert stats["pf"] == "N/A"
    assert stats["wr"] == 0.0


# --- _read_watchdog_state: non-dict JSON ------------------------------------

@pytest.mark.xfail(
    strict=True,
    reason="valid JSON non-dict watchdog state violates the -> dict contract "
           "and crashes main() on .get instead of falling back to defaults")
def test_read_watchdog_state_non_dict_falls_back_to_defaults(tmp_path, monkeypatch):
    wd = tmp_path / "wd.json"
    wd.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(dw, "WATCHDOG_STATE", wd)
    state = dw._read_watchdog_state()
    assert isinstance(state, dict)
    assert state["cooldown_resets_since_review"] == 0
    assert state["last_alert_cohort_c_n"] == 0


# --- _reset_cooldown: missing denormalized keys ------------------------------

@pytest.mark.xfail(
    strict=True,
    reason="_reset_cooldown cannot create denormalized keys missing from "
           "bot_state (UPDATE is a no-op), so the post-reset state has absent "
           "keys instead of a consistent zeroed cooldown")
def test_reset_cooldown_leaves_every_cooldown_key_present(tmp_path):
    db = tmp_path / "partial.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE bot_state (key TEXT, value_json TEXT)")
    conn.execute("INSERT INTO bot_state VALUES ('cash', '100.0')")
    conn.commit()
    conn.close()

    dw._reset_cooldown(db)

    for key in ("risk_consecutive_losses", "risk_cooldown_started_at",
                "risk_halted", "risk_halt_reason", "risk_halted_at"):
        assert dw._read_bot_state(db, key) is not None, key
    assert dw._read_bot_state(db, "cash") == "100.0"  # untouched


def test_reset_cooldown_writes_full_risk_state_blob_with_today_date(tmp_path):
    """The authoritative risk_state blob carries every reset field, including
    the UTC date-only daily_pnl_reset_date (gap8 checks only three keys)."""
    db = tmp_path / "blob.db"
    _make_db(db)
    # Seed a stale blob so the UPDATE path is exercised (a missing key is the
    # separate no-op defect covered by the xfail above).
    _seed(db, {"risk_state": json.dumps(
        {"consecutive_losses": 9, "cooldown_started_at": 999, "halted": True,
         "halt_reason": "x", "halted_at": 999.0, "daily_pnl_reset_date": "2020-01-01"})})
    dw._reset_cooldown(db)
    blob = json.loads(dw._read_bot_state(db, "risk_state"))
    assert blob["consecutive_losses"] == 0
    assert blob["cooldown_started_at"] == 0
    assert blob["halted"] is False
    assert blob["halt_reason"] == ""
    assert blob["halted_at"] == 0.0
    assert blob["daily_pnl_reset_date"] == \
        datetime.now(timezone.utc).strftime("%Y-%m-%d")


# --- main(): every-3rd-reset alert and cohort-50 one-shot dedupe -------------

def test_main_alerts_on_third_reset_only(env, monkeypatch):
    """The reset counter persists and the diagnose_adapt alert fires only on
    the 3rd reset (runs 1-2 post nothing; run 3 posts exactly one)."""
    alerts = []
    _mock_services(monkeypatch)
    monkeypatch.setattr(dw, "_backup_state_json",
                        lambda: str(env.tmp / "backup.json"))
    monkeypatch.setattr(dw, "_post_alert",
                        lambda et, body: alerts.append((et, body)))

    per_run = []
    for _ in range(3):
        _seed(env.db, {"risk_consecutive_losses": 5,
                       "risk_cooldown_started_at": 1000,
                       "risk_halted": "true"})
        before = len(alerts)
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            assert dw.main() == 0
        per_run.append(sum(
            1 for et, body in alerts[before:]
            if et == "watchdog.alert"
            and body.get("milestone") == "cooldown_reset_diagnose_adapt"))

    assert per_run == [0, 0, 1]
    diag = [b for et, b in alerts
            if et == "watchdog.alert"
            and b.get("milestone") == "cooldown_reset_diagnose_adapt"]
    assert len(diag) == 1 and diag[0]["resets"] == 3
    state = json.loads(env.wd.read_text(encoding="utf-8"))
    assert state["cooldown_resets_since_review"] == 3


def test_main_cohort_50_alert_fires_once_across_runs(env, monkeypatch):
    """last_alert_cohort_c_n dedupes the >=50 milestone: a second run at the
    same n must not re-alert."""
    alerts = []
    _mock_services(monkeypatch)
    monkeypatch.setattr(dw, "_backup_state_json",
                        lambda: str(env.tmp / "backup.json"))
    monkeypatch.setattr(dw, "_post_alert",
                        lambda et, body: alerts.append((et, body)))
    conn = sqlite3.connect(str(env.db))
    conn.executemany("INSERT INTO orders (id, pnl_dollars) VALUES (?, ?)",
                    [(i, 1.0) for i in range(350, 400)])
    conn.commit()
    conn.close()

    for _ in range(2):
        with patch.object(sys, "argv", ["dry_watchdog.py"]):
            assert dw.main() == 0

    cohort = [b for et, b in alerts
              if et == "watchdog.alert"
              and b.get("milestone") == "cohort_c_50_trades"]
    assert len(cohort) == 1 and cohort[0]["cohort_c_n"] == 50
    state = json.loads(env.wd.read_text(encoding="utf-8"))
    assert state["last_alert_cohort_c_n"] == 50


# --- main(): missing backup source must not crash ---------------------------

@pytest.mark.xfail(
    strict=True,
    reason="a missing kalshi-paper-state.json during a cooldown reset raises "
           "FileNotFoundError out of main() instead of logging the failure and "
           "continuing without resetting")
def test_main_missing_state_backup_does_not_crash(env, monkeypatch):
    _mock_services(monkeypatch)
    monkeypatch.setattr(dw, "STATE_JSON", env.tmp / "missing-state.json")
    logged = []
    monkeypatch.setattr(dw, "_append_log", lambda line: logged.append(line))
    _seed(env.db, {"risk_consecutive_losses": 5,
                   "risk_cooldown_started_at": 1000,
                   "risk_halted": "true"})

    with patch.object(sys, "argv", ["dry_watchdog.py"]):
        rc = dw.main()

    assert rc == 0
    assert any("backup" in line.lower() for line in logged)
    assert dw._read_bot_state(env.db, "risk_consecutive_losses") == "5"