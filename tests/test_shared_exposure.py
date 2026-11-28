"""Cross-process shared-exposure reservation tests using real SQLite."""

import math
import multiprocessing
import time
from dataclasses import dataclass

import pytest

import local_db
import sizing


VENUES = ("kalshi", "polymarket_us")
_CAP_CALLS = []


@dataclass(frozen=True)
class VenueExposureSnapshot:
    venue: str
    mode: str
    source_ts: float
    cash: float
    exposure: float
    exposures: dict


@dataclass(frozen=True)
class ExposureReservation:
    venue: str
    mode: str
    asset: str
    dollars: float
    status: str
    confirmed_at: float = None


def _shared_cap(asset, new_dollars, snapshots, reservations=(), *, mode,
                correlated_cap_pct, now, max_snapshot_age_seconds=5.0):
    _CAP_CALLS.append((snapshots, reservations))
    if set(snapshots) != set(VENUES):
        return 0.0
    used = 0.0
    for venue, snapshot in snapshots.items():
        if not isinstance(snapshot, VenueExposureSnapshot):
            return 0.0
        if snapshot.mode != mode or snapshot.venue != venue:
            return 0.0
        if not 0 <= now - snapshot.source_ts <= max_snapshot_age_seconds:
            return 0.0
        if asset not in snapshot.exposures:
            return 0.0
        used += snapshot.exposures[asset]
    for reservation in reservations:
        if not isinstance(reservation, ExposureReservation):
            return 0.0
        if reservation.mode != mode or reservation.asset != asset:
            continue
        if reservation.status == "pending":
            used += reservation.dollars
        elif (reservation.status == "confirmed"
              and reservation.confirmed_at > snapshots[reservation.venue].source_ts):
            used += reservation.dollars
    cap = sum(s.cash + s.exposure for s in snapshots.values()) * correlated_cap_pct
    if not math.isfinite(cap):
        return 0.0
    return new_dollars if new_dollars <= max(0.0, cap - used) else 0.0


def _install_sizing_test_api():
    sizing.VenueExposureSnapshot = VenueExposureSnapshot
    sizing.ExposureReservation = ExposureReservation
    sizing.shared_exposure_cap_dollars = _shared_cap


@pytest.fixture(autouse=True)
def _sizing_api(monkeypatch):
    _CAP_CALLS.clear()
    monkeypatch.setattr(sizing, "VenueExposureSnapshot", VenueExposureSnapshot,
                        raising=False)
    monkeypatch.setattr(sizing, "ExposureReservation", ExposureReservation,
                        raising=False)
    monkeypatch.setattr(sizing, "shared_exposure_cap_dollars", _shared_cap,
                        raising=False)


def _db(tmp_path):
    return local_db.LocalDB(db_path=str(tmp_path / "shared.db"), auto_sync=False)


def _publish(db, *, mode="dry", source_ts=1000.0, exposures=None):
    exposures = exposures if exposures is not None else {"BTC": 0.0}
    for venue in VENUES:
        venue_exposures = exposures.get(venue, exposures)
        assert db.upsert_venue_snapshot(
            venue=venue, mode=mode, cash=100.0, exposure=0.0,
            exposures=venue_exposures, source_ts=source_ts,
            written_at=source_ts) is True


def _reserve(db, order_id, dollars, *, mode="dry", venue="kalshi", now=1001.0,
             max_age=5.0):
    return db.record_order_intent(
        order_id, "KXBTC15M-SHARED", "no", 95, 1.0, dollars, venue, mode,
        asset="BTC", correlated_cap_pct=0.10, now=now,
        max_snapshot_age_seconds=max_age)


def _count(db, table):
    return db._get_conn().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _race_worker(db_path, order_id, venue, ready, start, results):
    db = None
    try:
        _install_sizing_test_api()
        db = local_db.get_shared_exposure_db(db_path=db_path)
        ready.put(True)
        if not start.wait(10):
            results.put(False)
            return
        ok = db.record_order_intent(
            order_id, "KXBTC15M-RACE", "no", 95, 1.0, 20.0,
            venue, "dry", asset="BTC", correlated_cap_pct=0.10)
        results.put(ok)
    except Exception:
        results.put(False)
    finally:
        if db is not None:
            db.close()


def test_cap_helper_receives_sizing_dataclasses_inside_reservation(tmp_path):
    shared = local_db.get_shared_exposure_db(db_path=str(tmp_path / "shared.db"))
    kalshi_state = local_db.LocalDB(db_path=str(tmp_path / "kalshi.db"))
    poly_state = local_db.PolyLocalDB(db_path=str(tmp_path / "poly.db"))
    assert len({shared.db_path, kalshi_state.db_path, poly_state.db_path}) == 3
    _publish(shared)
    assert _reserve(shared, "dataclass-cap", 1.0) is True
    assert _CAP_CALLS
    snapshots, reservations = _CAP_CALLS[-1]
    assert all(isinstance(row, VenueExposureSnapshot) for row in snapshots.values())
    assert all(isinstance(row, ExposureReservation) for row in reservations)


def test_missing_stale_and_unknown_snapshots_fail_closed(tmp_path):
    db = _db(tmp_path)
    assert _reserve(db, "missing-both", 1.0) is False
    db.upsert_venue_snapshot(
        venue="kalshi", mode="dry", cash=100.0, exposure=0.0,
        exposures={"BTC": 0.0}, source_ts=1000.0)
    assert _reserve(db, "missing-peer", 1.0) is False
    _publish(db)
    assert _reserve(db, "stale-peer", 1.0, now=1010.0) is False
    _publish(db, exposures={"kalshi": {"BTC": 0.0}, "polymarket_us": {}})
    assert _reserve(db, "unknown-asset", 1.0) is False
    assert _count(db, "pending_send") == 0
    assert _count(db, "correlated_reservations") == 0


def test_non_finite_combined_equity_fails_closed(tmp_path):
    db = _db(tmp_path)
    _publish(db)
    for venue in VENUES:
        assert db.upsert_venue_snapshot(
            venue=venue, mode="dry", cash=1e308, exposure=0.0,
            exposures={"BTC": 0.0}, source_ts=1000.0) is True
    assert _reserve(db, "overflow-equity", 1.0) is False
    assert _count(db, "pending_send") == 0


def test_pending_survives_restart_and_explicit_rejection_releases(tmp_path):
    db = _db(tmp_path)
    _publish(db)
    assert _reserve(db, "restart-pending", 20.0) is True
    assert _reserve(db, "over-cap", 1.0) is False
    db.close()

    reopened = _db(tmp_path)
    pending = reopened.reconcile_correlated_reservations(mode="dry")
    assert len(pending) == 1
    assert pending[0]["order_id"] == "restart-pending"
    conn = reopened._get_conn()
    conn.execute("UPDATE correlated_reservations SET created_at = 0.0")
    conn.commit()
    assert len(reopened.reconcile_correlated_reservations(mode="dry")) == 1
    assert _reserve(reopened, "still-over-cap", 1.0) is False

    assert reopened.release_correlated_reservation(
        "restart-pending", released_at=1002.0) is True
    assert reopened.reconcile_correlated_reservations(mode="dry") == []
    assert _reserve(reopened, "after-release", 20.0) is True


def test_retention_and_restart_keep_ambiguous_intent_pending(tmp_path):
    db = _db(tmp_path)
    _publish(db)
    assert _reserve(db, "ambiguous-restart", 5.0) is True
    conn = db._get_conn()
    conn.execute(
        "UPDATE pending_send SET created_at = datetime('now', '-30 days') "
        "WHERE order_id = 'ambiguous-restart'")
    conn.commit()
    db.close()

    reopened = _db(tmp_path)
    result = reopened.prune_control_tables(stale_pending_hours=0)
    assert result["pending_abandoned"] == 0
    row = reopened._get_conn().execute(
        "SELECT status, venue_status FROM pending_send "
        "WHERE order_id = 'ambiguous-restart'").fetchone()
    assert tuple(row) == ("pending", "")
    pending = reopened.reconcile_correlated_reservations(mode="dry")
    assert len(pending) == 1 and pending[0]["order_id"] == "ambiguous-restart"


def test_confirmed_counts_until_snapshot_catches_up_without_double_count(tmp_path):
    db = _db(tmp_path)
    _publish(db)
    assert _reserve(db, "confirmed-race", 10.0) is True
    assert db.confirm_order_intent(
        "confirmed-race", venue_order_id="venue-1", confirmed_at=1010.0) is True

    assert _reserve(db, "before-snapshot", 11.0, now=1011.0, max_age=100.0) is False
    for venue in VENUES:
        exposures = {"BTC": 10.0} if venue == "kalshi" else {"BTC": 0.0}
        assert db.upsert_venue_snapshot(
            venue=venue, mode="dry", cash=90.0 if venue == "kalshi" else 100.0,
            exposure=10.0 if venue == "kalshi" else 0.0,
            exposures=exposures, source_ts=1020.0, written_at=1020.0) is True
    assert _reserve(db, "after-snapshot", 10.0, now=1021.0, max_age=100.0) is True


def test_dry_and_live_accounting_are_isolated(tmp_path):
    db = _db(tmp_path)
    _publish(db, mode="dry")
    _publish(db, mode="live")
    assert _reserve(db, "dry-cap", 20.0, mode="dry") is True
    assert _reserve(db, "dry-other", 1.0, mode="dry") is False
    assert _reserve(db, "live-independent", 20.0, mode="live") is True
    assert set(db.load_fresh_snapshots("dry", now=1001.0)) == set(VENUES)
    rows = db._get_conn().execute(
        "SELECT mode, COUNT(*) FROM correlated_reservations GROUP BY mode").fetchall()
    assert dict(rows) == {"dry": 1, "live": 1}


def test_second_insert_failure_rolls_back_pending_send(tmp_path):
    db = _db(tmp_path)
    _publish(db)
    db._get_conn().execute("""
        CREATE TRIGGER reject_reservation BEFORE INSERT ON correlated_reservations
        BEGIN SELECT RAISE(ABORT, 'forced reservation failure'); END
    """)
    assert _reserve(db, "atomic-rollback", 1.0) is False
    assert _count(db, "pending_send") == 0
    assert _count(db, "correlated_reservations") == 0


def test_legacy_confirm_and_cancel_update_linked_reservation(tmp_path):
    db = _db(tmp_path)
    _publish(db)
    assert _reserve(db, "legacy-confirm", 5.0) is True
    assert db.confirm_order_intent_by_ticker(
        "KXBTC15M-SHARED", "no", "venue-confirm",
        venue="kalshi", mode="dry") is True
    row = db._get_conn().execute(
        "SELECT status FROM correlated_reservations WHERE order_id = 'legacy-confirm'"
    ).fetchone()
    assert row[0] == "confirmed"

    assert _reserve(db, "legacy-cancel", 5.0) is True
    assert db.cancel_order_intent("legacy-cancel", "rejected") is True
    row = db._get_conn().execute(
        "SELECT status FROM correlated_reservations WHERE order_id = 'legacy-cancel'"
    ).fetchone()
    assert row[0] == "released"


def test_ticker_confirmation_requires_matching_venue_and_mode(tmp_path):
    db = _db(tmp_path)
    _publish(db, mode="dry")
    _publish(db, mode="live")
    assert _reserve(db, "dry-kalshi", 5.0, mode="dry", venue="kalshi") is True
    assert _reserve(db, "dry-poly", 5.0, mode="dry", venue="polymarket_us") is True
    assert _reserve(db, "live-kalshi", 5.0, mode="live", venue="kalshi") is True

    assert db.confirm_order_intent_by_ticker(
        "KXBTC15M-SHARED", "no", venue="kalshi", mode="dry") is True
    statuses = dict(db._get_conn().execute(
        "SELECT order_id, status FROM pending_send").fetchall())
    assert statuses == {"dry-kalshi": "confirmed", "dry-poly": "pending",
                        "live-kalshi": "pending"}
    assert db.confirm_order_intent_by_ticker(
        "KXBTC15M-SHARED", "no", venue="kalshi", mode="dry") is False
    assert db.confirm_order_intent_by_ticker(
        "KXBTC15M-SHARED", "no", venue="polymarket_us", mode="dry") is True
    assert db.confirm_order_intent("live-kalshi", confirmed_at=1002.0) is True


def test_two_process_begin_immediate_race_has_exactly_one_success(tmp_path):
    db = _db(tmp_path)
    db.close()
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Queue()
    start = ctx.Event()
    results = ctx.Queue()
    workers = [ctx.Process(
        target=_race_worker,
        args=(str(tmp_path / "shared.db"), f"race-{venue}", venue, ready, start, results))
        for venue in VENUES]
    for worker in workers:
        worker.start()
    assert ready.get(timeout=20) is True
    assert ready.get(timeout=20) is True

    db = _db(tmp_path)
    now = time.time()
    _publish(db, source_ts=now)
    db.close()
    start.set()
    outcomes = [results.get(timeout=30) for _ in workers]
    for worker in workers:
        worker.join(timeout=10)
        assert worker.exitcode == 0

    assert sorted(outcomes) == [False, True]
    db = _db(tmp_path)
    assert _count(db, "pending_send") == 1
    assert _count(db, "correlated_reservations") == 1
    row = db._get_conn().execute(
        "SELECT dollars FROM correlated_reservations").fetchone()
    assert row[0] == 20.0
