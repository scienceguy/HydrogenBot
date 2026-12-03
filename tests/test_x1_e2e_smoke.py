"""X1 — smoke test wrapping scripts/e2e_smoke.py.

Runs the importable run_all() against an isolated temporary LocalDB and
asserts every pillar passes (a SKIP sub-check still counts as ok). Fast,
no n8n, no network beyond loopback.
"""

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import e2e_smoke
import n8n_client
import pytest


def hold_outbox_senders_for_module():
    """Stop real outbox sender threads for the smoke module.

    Rogue senders started by earlier tests deliver outbox rows from outside
    the smoke's mock window (dead ports / restored env), which drains or
    poisons the outbox the smoke asserts on. Setting n8n_client's stop gate
    exits pre-existing threads at their next loop check (~1s idle poll) and
    makes any newly started sender exit immediately without claiming rows.
    """
    n8n_client._outbox_stop.set()


def restore_outbox_senders_after_module(was_started=None):
    """Undo the module hold so later tests get normal sender behavior."""
    if was_started is None:
        was_started = n8n_client._outbox_sender_started
    n8n_client._outbox_stop.clear()
    if was_started:
        # Senders stopped by the hold are gone; spawn fresh ones so the
        # module leaves the process exactly as it found it.
        n8n_client._outbox_sender_started = False
        n8n_client._start_outbox_sender()


@pytest.fixture(autouse=True, scope="module")
def _hold_preexisting_outbox_senders():
    was_started = n8n_client._outbox_sender_started
    hold_outbox_senders_for_module()
    yield
    restore_outbox_senders_after_module(was_started)


def test_preexisting_outbox_sender_threads_are_held(tmp_path, monkeypatch):
    """Rogue-sender regression: real outbox sender threads started by earlier
    tests in the same pytest process must be stopped/held for the whole smoke
    module (not merely prevented from starting), and normal sender behavior
    must be restorable afterwards.
    """
    import threading
    import time

    import n8n_client
    from local_db import get_local_db

    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(tmp_path / "rogue.db"))
    db = get_local_db()

    # Simulate a pre-existing real sender started by an earlier test: allow
    # sending, spawn the real threads, then restore the started flag.
    was_started = n8n_client._outbox_sender_started
    n8n_client._outbox_stop.clear()
    n8n_client._outbox_sender_started = False
    try:
        n8n_client._start_outbox_sender()
    finally:
        n8n_client._outbox_sender_started = was_started
    assert any(t.name.startswith("n8n-outbox-") for t in threading.enumerate())

    hold_outbox_senders_for_module()
    try:
        # The real threads must actually exit (held), within a few idle polls.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if not any(t.name.startswith("n8n-outbox-") for t in threading.enumerate()):
                break
            time.sleep(0.1)
        assert not any(t.name.startswith("n8n-outbox-") for t in threading.enumerate())

        # And nothing may claim rows while held (rogue threads would claim
        # the pending row and deliver it to whatever client is mounted).
        row_id = db.insert_outbox_event(
            "test.rogue", "{}", delivery_class="critical", event_id="rogue-1")
        assert row_id is not None
        time.sleep(1.5)
        stats = db.get_outbox_stats()
        assert stats.get("pending:critical", 0) == 1, stats
    finally:
        restore_outbox_senders_after_module(was_started)
        # Re-arm the module-wide hold for the remaining tests in this module.
        hold_outbox_senders_for_module()

    # Normal behavior preserved: restore() leaves the sender state as found.
    assert n8n_client._outbox_sender_started == was_started


@pytest.fixture(autouse=True)
def _operator_identity_secret(monkeypatch):
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR",
                       e2e_smoke.WEBHOOK_SECRET)


def test_all_pillars_pass():
    results = e2e_smoke.run_all()
    assert results, "run_all() returned no results"
    failures = [(p, d) for p, ok, d in results if not ok]
    assert not failures, "pillars failed: %s" % "; ".join(
        f"{p}: {d}" for p, d in failures)


def test_isolation_survives_hostile_env(tmp_path, monkeypatch):
    """A shell exporting SUPERBOT_* must not redirect the smoke's DB writes."""
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    decoy_db = decoy_dir / "decoy.db"
    monkeypatch.setenv("SUPERBOT_DATA_DIR", str(decoy_dir))
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(decoy_db))

    # Re-executing the module top must force-set (not setdefault) the env.
    importlib.reload(e2e_smoke)
    assert not decoy_db.exists()
    assert list(decoy_dir.iterdir()) == []

    results = e2e_smoke.run_all()
    assert results, "run_all() returned no results"
    failures = [(p, d) for p, ok, d in results if not ok]
    assert not failures, "pillars failed: %s" % "; ".join(
        f"{p}: {d}" for p, d in failures)
    # Nothing was created at the decoy path by the reload or by run_all().
    assert not decoy_db.exists()
    assert list(decoy_dir.iterdir()) == []


REPO = Path(__file__).resolve().parent.parent


def test_smoke_subprocess_ignores_hostile_env(tmp_path):
    """scripts/e2e_smoke.py in a subprocess must force-point the env at a temp
    dir before local_db resolves its path — a hostile export must not win."""
    import os
    import subprocess

    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    decoy_db = decoy_dir / "decoy.db"
    env = {**os.environ,
           "SUPERBOT_DATA_DIR": str(decoy_dir),
           "SUPERBOT_LOCAL_DB_PATH": str(decoy_db)}
    env.pop("SUPERBOT_WEBHOOK_SECRET_OPERATOR", None)

    proc = subprocess.run([sys.executable, "scripts/e2e_smoke.py"],
                          cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (
        f"smoke exited {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
    assert "SUMMARY: 7/7 pillars passed" in proc.stdout
    assert list(decoy_dir.glob("*.db")) == []
    assert not decoy_db.exists()


def test_import_time_force_set_wins_over_hostile_env(tmp_path):
    """Importing the module must overwrite an exported SUPERBOT_* value."""
    import os
    import subprocess

    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    decoy_db = decoy_dir / "decoy.db"
    env = {**os.environ,
           "SUPERBOT_DATA_DIR": str(decoy_dir),
           "SUPERBOT_LOCAL_DB_PATH": str(decoy_db)}

    snippet = (
        "import importlib.util\n"
        "spec = importlib.util.spec_from_file_location('e2e_smoke_sub', 'scripts/e2e_smoke.py')\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "print(m.os.environ['SUPERBOT_LOCAL_DB_PATH'])\n"
        "print(m.os.environ['SUPERBOT_DATA_DIR'])\n"
    )
    proc = subprocess.run([sys.executable, "-c", snippet],
                          cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (
        f"import exited {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
    lines = [l for l in proc.stdout.splitlines() if l.strip()]
    assert len(lines) >= 2, f"expected 2 env lines, got: {proc.stdout!r}"
    assert str(decoy_dir) not in lines[0]
    assert str(decoy_dir) not in lines[1]
