"""Shared cross-venue exposure caps fail closed on incomplete snapshots."""
import logging
import sys

import pytest

import sizing


NOW = 1000.0


def _snapshot(venue, exposures, mode="dry", source_ts=NOW):
    cash = 50.0 - sum(exposures.values())
    return sizing.VenueExposureSnapshot(
        venue=venue, mode=mode, source_ts=source_ts, cash=cash,
        exposure=sum(exposures.values()), exposures=exposures)


def _snapshots(mode="dry", kalshi=None, polymarket=None):
    return {
        "kalshi": _snapshot("kalshi", kalshi if kalshi is not None else {"BTC": 0.0, "ETH": 0.0}, mode),
        "polymarket_us": _snapshot("polymarket_us", polymarket if polymarket is not None else {"BTC": 0.0, "ETH": 0.0}, mode),
    }


def _reservation(venue="kalshi", asset="BTC", dollars=2.0,
                 status="pending", confirmed_at=None, mode="dry"):
    return sizing.ExposureReservation(
        venue=venue, mode=mode, asset=asset, dollars=dollars,
        status=status, confirmed_at=confirmed_at)


def _cap(asset="BTC", new_dollars=9.0, snapshots=None, reservations=(),
         mode="dry", now=NOW):
    return sizing.shared_exposure_cap_dollars(
        asset, new_dollars, snapshots if snapshots is not None else _snapshots(),
        reservations=reservations, mode=mode, correlated_cap_pct=0.10,
        now=now, max_snapshot_age_seconds=5.0)


def test_sequential_cap_nine_plus_nine_against_ten_rejects_second_order():
    snapshots = _snapshots()
    assert _cap(snapshots=snapshots) == 9.0
    snapshots["kalshi"].exposures["BTC"] = 9.0
    assert _cap(snapshots=snapshots) == 0.0
    assert _cap(new_dollars=1.0, snapshots=snapshots) == 1.0


def test_different_asset_has_an_independent_cap():
    snapshots = _snapshots(kalshi={"BTC": 9.0, "ETH": 0.0})
    assert _cap(asset="ETH", snapshots=snapshots) == 9.0


def test_missing_or_stale_peer_fails_closed():
    snapshots = _snapshots()
    del snapshots["polymarket_us"]
    assert _cap(snapshots=snapshots) == 0.0
    snapshots = _snapshots()
    snapshots["polymarket_us"].source_ts = NOW - 5.01
    assert _cap(snapshots=snapshots) == 0.0


def test_unknown_asset_in_either_venue_fails_closed():
    assert _cap(asset="SOL") == 0.0
    snapshots = _snapshots(polymarket={"ETH": 0.0})
    assert _cap(snapshots=snapshots) == 0.0


def test_dry_and_live_snapshots_are_separate_namespaces():
    assert _cap(mode="live", snapshots=_snapshots(mode="dry")) == 0.0
    live = _snapshots(mode="live", kalshi={"BTC": 9.0, "ETH": 0.0})
    assert _cap(mode="live", snapshots=live) == 0.0


def test_pending_reservation_counts_toward_used_exposure():
    reservations = [_reservation(dollars=2.0)]
    assert _cap(reservations=reservations) == 0.0
    assert _cap(new_dollars=8.0, reservations=reservations) == 8.0


def test_only_confirmed_reservation_newer_than_its_snapshot_counts():
    old = [_reservation(status="confirmed", confirmed_at=NOW)]
    new = [_reservation(status="confirmed", confirmed_at=NOW + 0.01)]
    assert _cap(reservations=old) == 9.0
    assert _cap(reservations=new) == 0.0
    assert _cap(new_dollars=8.0, reservations=new) == 8.0


@pytest.mark.parametrize("bad_exposure", [-0.01, float("nan"), float("inf")])
def test_invalid_exposure_fails_closed(bad_exposure):
    snapshots = _snapshots(kalshi={"BTC": bad_exposure, "ETH": 0.0})
    assert _cap(snapshots=snapshots) == 0.0


def test_helper_does_not_export_monetary_values(monkeypatch, caplog):
    class ExportTrap:
        def __getattr__(self, name):
            raise AssertionError("unexpected export: " + name)

    monkeypatch.setitem(sys.modules, "n8n_client", ExportTrap())
    monkeypatch.setitem(sys.modules, "mempalace_bridge", ExportTrap())
    with caplog.at_level(logging.DEBUG):
        assert _cap() == 9.0
    assert caplog.text == ""
