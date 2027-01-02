#!/usr/bin/env python3
"""GAP112-10 fifth-pass edge audit of local_db.py (repo root, 3430 lines).

Earlier passes: GAP104-23 (28 tests: control-state breaker, backup dir,
get_poly_db/shared-exposure wiring, env/unicode/long-key edge cases) and
GAP63-17 (54 tests: init/signals/bot-state/PNL/orders/PolyLocalDB,
duplicate idempotency, empty batch, concurrency) plus the migration audit and
thread-safety files. They cover the data-plane basics but not the retention,
backup/restore, outbox-claim, control-command, bus-inbox and latency surfaces,
and none of them pins the boundary/limit semantics this pass probes.

Every test here is DRY/mocked: tmp_path or tempfile DBs, monkeypatched
methods, no network, no keys, no live services, no production edits. ASCII
only.

Filled gaps (not covered by the earlier passes):
  * record_latency: nan/None are rejected (False, no row) while inf/-5/0 are
    accepted and stored verbatim - no clamping or validation, pinned as-is.
  * get_latency_stats: the LIMIT caps raw rows BEFORE grouping by stage, so a
    small limit can drop a whole stage; limit=0 is empty and SQLite's negative
    LIMIT means "no limit" (not clamped); p50/p95 indexing (n//2, min(n-1,
    95%)) pinned on a 3-row stage.
  * prune_control_tables: the cutoff is strict '<' against a second-granularity
    created_at, so an old row is deleted at keep_days=0 while a future-dated
    row survives; the same-second boundary (created_at == now is not < now) is
    documented but deliberately NOT asserted - asserting it would flake on a
    1s clock tick.
  * maybe_nightly_maintenance: the 20h marker gate (second call returns
    {"skipped": True}), the stamp is written even when the backup fails
    (backup_to monkeypatched to None: checked True / backup None / stamp still
    written - a retry gap worth noting), and a corrupt NEWEST backup is
    skipped in favour of the older good one on restore.
  * event_outbox: duplicate event_id returns the existing rowid; claim limit=0
    is empty and limit=-1 is "no limit" (SQLite semantics); an immediate
    re-claim returns nothing until claimed_at ages past claim_ttl_seconds
    (backdated, then reclaimed with a positive TTL); the lane filter is
    exact; mark_outbox_sent removes the row from the pending pool; and any
    claim error drops the cached thread connection so the next call recovers.
  * control_inbox: duplicate nonce is a replay (None), an EMPTY nonce is
    accepted unvalidated, pending is oldest-first, a terminal result removes
    the row from pending, and limit=0/[-1] follow the same SQLite semantics.
  * bus_inbox: a duplicate message_id returns the EXISTING rowid (durable
    dedupe) instead of inserting, so 3 calls with 2 ids leave 2 pending.
  * backups: prune_backups keep=0 removes all and keep=3 keeps the newest
    three; backup_to accepts a pathlib.Path and returns a str path.
  * _clean_exposures: numeric strings are coerced, bools to 1.0/0.0, but any
    inf/nan/negative/None value rejects the WHOLE dict (all-or-nothing, not a
    per-key drop) - pinned as the fail-closed behavior.

No strict xfails are used: every probed edge here is either intentional and
documented, or invalid input characterized as-is. No defect was confirmed that
warrants turning a green assertion into an xfail alarm.
"""

import importlib.util
import os
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/local_db.py")
_spec = importlib.util.spec_from_file_location("local_db", TOOL_PATH)
local_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(local_db)

LocalDB = local_db.LocalDB


def _db(tmp_path, name="t.db"):
    return LocalDB(os.path.join(str(tmp_path), name))


def _rows(db, sql, params=()):
    return db._get_conn().execute(sql, params).fetchall()


# --- latency: rejection vs acceptance, and the pre-grouping LIMIT ----------


def test_record_latency_rejects_nan_none_but_accepts_inf_negative_zero(tmp_path):
    """nan/None are rejected (False, no row); inf/-5/0 are accepted and stored
    verbatim - the function does not clamp or validate non-finite/negative
    input. Pinned as-is."""
    db = _db(tmp_path)
    assert db.record_latency("st", float("nan")) is False
    assert db.record_latency("st", None) is False
    assert db.get_latency_stats("st") == []
    assert db.record_latency("st", float("inf")) is True
    assert db.record_latency("st", -5.0) is True
    assert db.record_latency("st", 0.0) is True
    stats = db.get_latency_stats("st")
    assert stats[0]["count"] == 3
    # vals sorted [-5.0, 0.0, inf]: avg/p95/max are inf, p50 is the middle
    assert stats[0]["avg_ms"] == float("inf")
    assert stats[0]["p50_ms"] == 0.0
    assert stats[0]["p95_ms"] == float("inf")
    assert stats[0]["max_ms"] == float("inf")


def test_get_latency_stats_limits_raw_rows_before_grouping_and_p50_p95(tmp_path):
    """LIMIT is applied to raw rows (ORDER BY id DESC) before grouping by
    stage, so limit=2 with three stages present returns two stages only;
    limit=0 is empty; limit=-1 is SQLite's 'no limit', not a clamped zero.
    p50/p95 use n//2 and min(n-1, int(n*0.95))."""
    db = _db(tmp_path)
    for stage in ("a", "b", "c"):
        db.record_latency(stage, 1.0)
    assert len(db.get_latency_stats(limit=0)) == 0
    assert [r["stage"] for r in db.get_latency_stats(limit=1)] == ["c"]
    assert sorted(r["stage"] for r in db.get_latency_stats(limit=2)) == ["b", "c"]
    assert len(db.get_latency_stats(limit=-1)) == 3
    assert len(db.get_latency_stats()) == 3
    assert db.get_latency_stats(stage="b")[0]["count"] == 1

    db2 = _db(tmp_path, "t2.db")
    for v in (1.0, 2.0, 3.0):
        db2.record_latency("st", v)
    s = db2.get_latency_stats("st")[0]
    assert (s["count"], s["avg_ms"], s["p50_ms"], s["p95_ms"], s["max_ms"]) == (
        3, 2.0, 2.0, 3.0, 3.0)


# --- retention: strict '<' against second-granularity created_at ----------


def test_prune_control_tables_deletes_old_rows_and_keeps_future_at_zero_days(tmp_path):
    """prune_control_tables deletes rows with created_at < now - N days using
    a strict '<' against a SECOND-granularity timestamp. At keep_days=0 an
    old row is deleted while a future-dated row survives. The same-second
    boundary (a row stamped exactly now is not strictly older) is documented
    but not asserted - it would flake on a 1s clock tick."""
    db = _db(tmp_path)
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO latency_measurements (stage, duration_ms, created_at) "
        "VALUES (?, ?, ?)", ("old", 1.0, "2020-01-01 00:00:00"))
    conn.execute(
        "INSERT INTO latency_measurements (stage, duration_ms, created_at) "
        "VALUES (?, ?, ?)", ("future", 2.0, "2999-01-01 00:00:00"))
    conn.commit()
    r = db.prune_control_tables(latency_keep_days=0)
    assert r["latency_deleted"] == 1
    assert sorted(x["stage"] for x in db.get_latency_stats()) == ["future"]

    # a fresh row survives keep_days=1
    db.record_latency("fresh", 3.0)
    r1 = db.prune_control_tables(latency_keep_days=1)
    assert r1["latency_deleted"] == 0
    assert "fresh" in [x["stage"] for x in db.get_latency_stats()]


# --- nightly maintenance: marker gate, swallowed backup failure ----------


def test_maybe_nightly_maintenance_backups_once_then_skips_and_swallows_failure(
        tmp_path, monkeypatch):
    """First call backs up and writes .last_maintenance; a second call inside
    NIGHTLY_INTERVAL_S returns {'skipped': True}. A failing backup (monkeypatched
    to None) is swallowed: checked True / backup None, and the stamp is STILL
    written - a retry gap (next attempt waits 20h)."""
    db = _db(tmp_path)
    first = db.maybe_nightly_maintenance(str(tmp_path))
    assert first["checked"] is True
    assert first.get("backup") and os.path.basename(first["backup"]).endswith(".bak")
    assert os.path.exists(os.path.join(str(tmp_path), ".last_maintenance"))
    assert db.maybe_nightly_maintenance(str(tmp_path)) == {"skipped": True}

    db2 = _db(tmp_path, "t2.db")
    monkeypatch.setattr(db2, "backup_to", lambda bd=None: None)
    out = db2.maybe_nightly_maintenance(str(tmp_path / "b2"))
    assert out["checked"] is True and out["backup"] is None
    assert os.path.exists(os.path.join(str(tmp_path / "b2"), ".last_maintenance"))


# --- event outbox: dedupe, claim semantics, reclaim, error recovery ----


def test_insert_outbox_event_duplicate_event_id_returns_existing_rowid(tmp_path):
    """A duplicate event_id is a replay: the existing rowid is returned and
    no second row is inserted."""
    db = _db(tmp_path)
    first = db.insert_outbox_event("ev", "{}", delivery_class="critical",
                                   event_id="e1")
    dup = db.insert_outbox_event("ev2", "{}", delivery_class="normal",
                                event_id="e1")
    assert first == dup
    assert _rows(db, "SELECT COUNT(*) FROM event_outbox WHERE event_id='e1'")[0][0] == 1


def test_claim_pending_outbox_events_limits_lane_reclaim_and_sent_exclusion(tmp_path):
    """Claim semantics: limit=0 is empty, limit=-1 is 'no limit' (SQLite);
    an immediate re-claim returns nothing until claimed_at ages past the TTL;
    a positive TTL after backdating reclaims; the lane filter is exact; and a
    row marked sent leaves the pending pool."""
    db = _db(tmp_path)
    c1 = db.insert_outbox_event("critical_evt", "{}", delivery_class="critical",
                                event_id="e1")
    n1 = db.insert_outbox_event("normal_evt", "{}", delivery_class="normal",
                                event_id="e2")
    assert len(db.claim_pending_outbox_events(limit=0)) == 0
    claimed = db.claim_pending_outbox_events(limit=-1)
    assert sorted(r["event_id"] for r in claimed) == ["e1", "e2"]
    assert db.claim_pending_outbox_events(limit=10) == []  # in flight, not expired

    conn = db._get_conn()
    conn.execute("UPDATE event_outbox SET claimed_at = datetime('now','-1 hour')")
    conn.commit()
    reclaimed = db.claim_pending_outbox_events(limit=10, claim_ttl_seconds=60)
    assert sorted(r["event_id"] for r in reclaimed) == ["e1", "e2"]

    # lane filter on a fresh DB: exact class match
    db2 = _db(tmp_path, "t2.db")
    db2.insert_outbox_event("c", "{}", delivery_class="critical", event_id="kc")
    db2.insert_outbox_event("n", "{}", delivery_class="normal", event_id="kn")
    assert [r["event_id"] for r in db2.claim_pending_outbox_events(
        limit=10, lane="critical")] == ["kc"]
    assert [r["event_id"] for r in db2.claim_pending_outbox_events(
        limit=10, lane="normal")] == ["kn"]

    # mark sent removes it from the pool (uses the outbox ROW id, not event_id)
    db3 = _db(tmp_path, "t3.db")
    row_id = db3.insert_outbox_event("x", "{}", delivery_class="normal", event_id="z1")
    assert len(db3.claim_pending_outbox_events(limit=10)) == 1
    assert db3.mark_outbox_sent(row_id) is True
    assert db3.claim_pending_outbox_events(limit=10) == []


def test_claim_pending_outbox_events_resets_cached_connection_on_error(tmp_path):
    """The deliberate I2 fix: when the claim UPDATE raises, the error is
    swallowed, the cached thread connection is dropped, and the next call
    opens a fresh one and succeeds - no row is lost."""
    db = _db(tmp_path)
    db.insert_outbox_event("x", "{}", delivery_class="normal", event_id="z1")
    original = db._execute_outbox_write

    def boom(*args, **kwargs):
        raise RuntimeError("forced")

    db._execute_outbox_write = boom  # type: ignore[method-assign]
    assert db.claim_pending_outbox_events(limit=5) == []
    assert db._local.conn is None
    db._execute_outbox_write = original  # type: ignore[method-assign]
    recovered = db.claim_pending_outbox_events(limit=5)
    assert len(recovered) == 1


# --- control inbox: nonce replay, empty nonce, lifecycle, limits ----------


def test_enqueue_control_command_dedupes_nonce_accepts_empty_nonce_and_lifecycle(tmp_path):
    """Duplicate nonce is a replay (None); an EMPTY nonce is accepted
    unvalidated (characterization - no nonce format check); pending is
    oldest-first; a terminal result removes the row from pending; limit=0 is
    empty and limit=-1 is 'no limit'."""
    db = _db(tmp_path)
    rid = db.enqueue_control_command("kill", "agent1", "nonce1", 1, "{}", "sig")
    dup = db.enqueue_control_command("kill", "agent1", "nonce1", 2, "{}", "sig")
    empty = db.enqueue_control_command("kill", "agent1", "", 3, "{}", "sig")
    assert rid is not None and dup is None and empty is not None and empty != rid
    assert [p["id"] for p in db.get_pending_control_commands()] == [rid, empty]
    assert db.set_control_command_result(rid, "applied", "done") is True
    assert [p["id"] for p in db.get_pending_control_commands()] == [empty]
    assert db.get_pending_control_commands(limit=0) == []
    assert len(db.get_pending_control_commands(limit=-1)) == 1


# --- bus inbox: durable duplicate dedupe --------------------------------


def test_enqueue_bus_message_duplicate_returns_existing_rowid(tmp_path):
    """A duplicate message_id returns the EXISTING rowid instead of inserting,
    so 3 calls with 2 unique ids leave 2 pending rows."""
    db = _db(tmp_path)
    a = db.enqueue_bus_message("m1", "text", "pi", "corr1", "body")
    b = db.enqueue_bus_message("m1", "text", "pi", "corr1", "body")
    c = db.enqueue_bus_message("m2", "text", "pi", "corr1", "body")
    assert a == b
    assert a != c
    pending = db.get_pending_bus_messages()
    assert len(pending) == 2
    assert sorted(p["message_id"] for p in pending) == ["m1", "m2"]


# --- backups: retention knobs, pathlib, restore with a corrupt newest ----


def test_prune_backups_keep_zero_removes_all_and_keep_three_keeps_newest(tmp_path):
    """prune_backups keep=0 deletes every backup of this DB; keep=3 keeps the
    newest three (list_backups is newest-first)."""
    db = _db(tmp_path)
    for _ in range(10):
        assert db.backup_to(str(tmp_path)) is not None
    # backup_to self-prunes to BACKUP_KEEP on every call, so 10 writes leave
    # the newest BACKUP_KEEP (7) - the built-in default prune is pinned here
    assert len(db.list_backups(str(tmp_path))) == local_db.BACKUP_KEEP
    db.prune_backups(str(tmp_path), keep=3)
    assert len(db.list_backups(str(tmp_path))) == 3
    db.prune_backups(str(tmp_path), keep=0)
    assert db.list_backups(str(tmp_path)) == []


def test_backup_to_accepts_pathlib_and_restore_skips_corrupt_newest(tmp_path):
    """backup_to accepts a pathlib.Path and returns a str path that
    list_backups finds. restore_latest_backup with no backups returns False;
    with a corrupt NEWEST backup it skips it and restores the older good one
    (the live DB rolls back to that state)."""
    db = _db(tmp_path)
    bd = tmp_path / "baks"
    p = db.backup_to(bd)
    assert isinstance(p, str)
    assert db.list_backups(bd) == [os.path.basename(p)]

    db2 = _db(tmp_path, "t2.db")
    assert db2.restore_latest_backup(str(tmp_path / "empty")) is False

    db2.set_bot_state("k", "v1")
    db2.backup_to(str(tmp_path / "baks"))
    db2.set_bot_state("k", "v2")
    db2.backup_to(str(tmp_path / "baks"))
    corrupt = os.path.join(str(tmp_path / "baks"),
                           "t2.db.99999999999999999999Z.bak")
    with open(corrupt, "wb") as f:
        f.write(b"not a sqlite database")
    assert db2.restore_latest_backup(str(tmp_path / "baks")) is True
    assert db2.get_bot_state("k") == "v2"  # restored from the good older backup


# --- _clean_exposures: coercion vs all-or-nothing rejection ----------


def test_clean_exposures_coerces_numeric_strings_and_rejects_any_bad_value(tmp_path):
    """_clean_exposures coerces numeric strings and bools (1.0/0.0) but
    rejects the WHOLE dict with None if ANY value is inf/nan/negative/None -
    all-or-nothing, not a per-key drop. An empty dict passes through."""
    clean = local_db.LocalDB._clean_exposures
    assert clean({"A": 1.0, "B": 2.0}) == {"A": 1.0, "B": 2.0}
    assert clean({}) == {}
    assert clean({"A": True, "B": False}) == {"A": 1.0, "B": 0.0}
    assert clean({"A": "2.5"}) == {"A": 2.5}
    for bad in (float("nan"), float("inf"), -1.0, None):
        assert clean({"A": 1.0, "B": bad}) is None