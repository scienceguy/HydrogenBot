"""SQLite-only behavior and removal of remote sync producers."""

import os
from pathlib import Path
import subprocess
import sys

import config
import emit


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import heartbeat_watchdog  # noqa: E402
import scheduled_jobs  # noqa: E402


def test_local_modules_and_auto_sync_need_no_supabase(tmp_path):
    """An import attempt or background thread fails this subprocess check."""
    db_path = tmp_path / "sqlite-only.db"
    code = r"""
import sys
import threading

class NoSupabase:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "supabase_client" or fullname.startswith("supabase."):
            raise AssertionError("attempted Supabase import: " + fullname)
        return None

sys.meta_path.insert(0, NoSupabase())
import emit
import local_db
import pnl_reconcile

before = {thread.ident for thread in threading.enumerate()}
db = local_db.LocalDB(db_path=sys.argv[1], auto_sync=True)
after = {thread.ident for thread in threading.enumerate()}
assert after == before, "auto_sync started a background thread"
assert db.set_bot_state("offline_probe", {"ok": True}) is True
assert db.get_bot_state("offline_probe") == {"ok": True}
assert db.insert_order({
    "ts": "2026-11-28T00:00:00+00:00", "ticker": "KXBTC15M-OFFLINE",
    "side": "no", "action": "buy", "contracts": 1, "price_cents": 95,
    "order_id": "offline-entry", "status": "resting", "fees_dollars": 0.0,
    "cycles": 0,
}) is True
assert db.record_order_intent(
    "offline-entry", "KXBTC15M-OFFLINE", "no", 95, 1, 0.95,
    "kalshi", "dry") is True
pending = db.get_pending_sends()
assert len(pending) == 1 and pending[0]["order_id"] == "offline-entry"
db.close()
"""
    env = dict(os.environ)
    env.update({
        "SUPABASE_URL": "http://127.0.0.1:9",
        "SUPABASE_SERVICE_KEY": "test-not-a-secret",
        "SUPABASE_KEY_FILE": str(tmp_path / "missing-credential-file"),
    })
    proc = subprocess.run(
        [str(REPO / ".venv" / "bin" / "python"), "-c", code, str(db_path)],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_remote_sync_configuration_is_gone_but_local_reconcile_remains():
    for name in (
        "LOCAL_DB_SYNC_INTERVAL",
        "LOCAL_DB_SYNC_BREAKER_MAX_FAILURES",
        "LOCAL_DB_SYNC_BREAKER_COOLDOWN_SECONDS",
        "LOCAL_DB_SYNC_MAX_ROW_ATTEMPTS",
        "LOCAL_DB_SYNC_MAX_BACKOFF_SECONDS",
    ):
        assert not hasattr(config, name)
    assert config.PNL_RECONCILE_INTERVAL_S > 0
    assert config.PNL_DRIFT_TOLERANCE >= 0
    assert config.RETENTION_SYNC_QUARANTINE_DAYS > 0


def test_no_sync_lag_emitter_or_scheduled_producer_remains():
    assert not hasattr(emit, "emit_sync_lag")
    assert all(job[0] != "sync-lag" for job in scheduled_jobs.JOBS)
    assert scheduled_jobs._alert_type_from_job("sync-lag", {}) == "unknown"
    assert not (REPO / "scripts" / "sync_lag_alert.py").exists()


def test_legacy_quarantine_rows_remain_readable(tmp_path):
    import local_db

    db = local_db.LocalDB(db_path=str(tmp_path / "legacy.db"), auto_sync=True)
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO sync_quarantine "
        "(table_name, pk, row_json, attempts, last_error) "
        "VALUES ('orders', 'legacy-1', '{\"order_id\": \"legacy-1\"}', 3, 'old')")
    conn.commit()
    assert db.quarantine_count() == 1
    row = conn.execute(
        "SELECT table_name, pk, row_json FROM sync_quarantine").fetchone()
    assert tuple(row) == ("orders", "legacy-1", '{"order_id": "legacy-1"}')
    db.close()


def test_smoke_names_local_sqlite_persistence_without_running_traders():
    import e2e_smoke

    assert callable(e2e_smoke.check_pillar_5_local_db)
    assert not hasattr(e2e_smoke, "check_pillar_5_db_mirror")


def test_heartbeat_db_skip_names_local_sqlite(monkeypatch):
    import local_db

    def _unavailable():
        raise RuntimeError("offline")

    monkeypatch.setattr(local_db, "get_local_db", _unavailable)
    verdict = heartbeat_watchdog.check("kalshi", max_age_s=1200)
    assert verdict == {
        "alert": False, "skipped": "local SQLite unavailable", "trader": "kalshi"
    }
