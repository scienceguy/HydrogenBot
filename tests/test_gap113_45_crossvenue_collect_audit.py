#!/usr/bin/env python3
"""GAP113-45: crossvenue_collect.py deep edge audit (DRY test-only).

PRIOR SUITES (not duplicated here):
- test_gap48_19_gap48_crossvenue_collect.py: append dir/writes/appends/empty;
  snapshot skip logic (no spot, no spot for asset, kalshi/poly unavailable
  ok=False+rungs=0, empty events), row shape/rounding, pm ladder selection
  (updown vs legacy), multiple rungs; main --once (writes/returns 0, empty
  rows no file, tolerates snapshot exception).
- test_gap107_05_gap107_crossvenue_collect_audit.py: append OSError propagation;
  snapshot skip logic (parse_kalshi_event None skips, kalshi ok=True single
  rung, kalshi ok=False single rung, poly ok=True single rung, empty
  price_sources ValueError, sigma None skips, sigma=0 accepted, spot=0
  accepted, minutes_left zero/negative, non-finite values served, single
  source dispersion=0, ETH asset not in spots skipped); main --interval stop
  flag/SIGTERM/looping.

GENUINE OPEN GAPS pinned in THIS file:
  G1 snapshot: candidate_pm_slugs returns empty -> no rows (no slugs).
  G2 snapshot: three_way returns empty -> no rows.
  G3 snapshot: discover_kalshi_events raises -> propagates out of snapshot().
  G4 snapshot: kalshi ok=True with 0 rungs passes (ok or len==1 guard).
  G5 snapshot: kalshi ok=False with 2+ rungs skipped.
  G6 append: non-serializable row -> TypeError from json.dumps propagates.
  G7 append: OUT_DIR is an existing file -> mkdir raises FileExistsError.
  G8 snapshot: price_sources non-numeric values -> TypeError on dispersion.

Pure/mocked fixtures — no live network, keys, services, or production edits.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import crossvenue_collect as ccv  # noqa: E402


def _ladder(ok=True, rungs=3, expiry=None):
    if expiry is None:
        expiry = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    return SimpleNamespace(
        ok=ok,
        expiry_et=expiry,
        sorted_rungs=lambda: list(range(rungs)),
    )


def _three_way_row(**over):
    row = {
        "minutes_left": 12.3456789,
        "strike": 100000.0,
        "fair": 0.5123456,
        "kalshi": 0.5011111,
        "poly": 0.5222222,
        "kalshi_edge_c": 1.123456,
        "poly_edge_c": -0.987654,
        "kalshi_bid": 0.49,
        "kalshi_ask": 0.51,
        "poly_bid": 0.51,
        "poly_ask": 0.53,
    }
    row.update(over)
    return row


def _patch_spot(monkeypatch, px=100000.0, sigma=0.0001, sources=None):
    sources = sources if sources is not None else {"venueA": 100000.0, "venueB": 100001.0}
    monkeypatch.setattr(ccv.binance_feed, "composite_price", lambda s: px)
    monkeypatch.setattr(ccv.binance_feed, "sigma_per_minute", lambda s: sigma)
    monkeypatch.setattr(ccv.binance_feed, "price_sources", lambda s: sources)


def _patch_event(monkeypatch, events, parsed=None, kalshi=None, poly=None,
                 slugs=None, three=None):
    parsed = parsed if parsed is not None else ("BTC", datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc))
    kalshi = kalshi if kalshi is not None else _ladder()
    poly = poly if poly is not None else _ladder()
    slugs = slugs if slugs is not None else ["slug-xyz"]
    three = three if three is not None else [_three_way_row()]
    monkeypatch.setattr(ccv.cv, "discover_kalshi_events", lambda: list(events))
    monkeypatch.setattr(ccv.cv, "parse_kalshi_event", lambda e: parsed)
    monkeypatch.setattr(ccv.cv, "fetch_kalshi_ladder", lambda e: kalshi)
    monkeypatch.setattr(ccv.cv, "candidate_pm_slugs", lambda asset, exp: list(slugs))
    monkeypatch.setattr(ccv.cv, "fetch_pm_ladder_us", lambda s: poly)
    monkeypatch.setattr(ccv.cv, "fetch_pm_ladder", lambda s: poly)
    monkeypatch.setattr(ccv.cv, "three_way",
                        lambda k, p, spot, sigma, now=None: [dict(r) for r in three])
    return kalshi, poly


def _make_out_dir(tmp_path, monkeypatch):
    d = tmp_path / "crossvenue"
    monkeypatch.setattr(ccv, "OUT_DIR", d)
    return d


# ===========================================================================
# G1: candidate_pm_slugs empty -> no rows
# ===========================================================================

class TestSlugsEmpty:
    def test_candidate_pm_slugs_empty_returns_no_rows(self, monkeypatch):
        """No slugs -> nothing to join -> empty snapshot."""
        _patch_spot(monkeypatch)
        _patch_event(monkeypatch, ["EVENT1"], slugs=[])
        assert ccv.snapshot() == []


# ===========================================================================
# G2: three_way empty -> no rows
# ===========================================================================

class TestThreeWayEmpty:
    def test_three_way_empty_returns_no_rows(self, monkeypatch):
        """three_way yields nothing -> no rows appended for the event/slug."""
        _patch_spot(monkeypatch)
        _patch_event(monkeypatch, ["EVENT1"], three=[])
        assert ccv.snapshot() == []


# ===========================================================================
# G3: discover_kalshi_events raises -> propagates out of snapshot()
# ===========================================================================

class TestDiscoverRaises:
    def test_discover_kalshi_events_exception_propagates(self, monkeypatch):
        """snapshot() does not catch collaborator failures; the exception
        propagates out of snapshot() (main() is the only catcher)."""
        _patch_spot(monkeypatch)
        monkeypatch.setattr(ccv.cv, "discover_kalshi_events",
                            lambda: (_ for _ in ()).throw(RuntimeError("feed down")))
        with pytest.raises(RuntimeError, match="feed down"):
            ccv.snapshot()


# ===========================================================================
# G4: kalshi ok=True with 0 rungs passes (ok or len==1)
# ===========================================================================

class TestKalshiOkTrueZeroRungs:
    def test_kalshi_ok_true_zero_rungs_passes(self, monkeypatch):
        """ok=True short-circuits the guard even with zero rungs."""
        _patch_spot(monkeypatch)
        _patch_event(monkeypatch, ["EVENT1"], kalshi=_ladder(ok=True, rungs=0))
        rows = ccv.snapshot()
        assert len(rows) == 1


# ===========================================================================
# G5: kalshi ok=False with 2+ rungs skipped
# ===========================================================================

class TestKalshiOkFalseMultipleRungs:
    def test_kalshi_ok_false_two_rungs_skipped(self, monkeypatch):
        """ok=False and len(rungs)!=1 -> skipped despite having rungs."""
        _patch_spot(monkeypatch)
        _patch_event(monkeypatch, ["EVENT1"], kalshi=_ladder(ok=False, rungs=2))
        assert ccv.snapshot() == []


# ===========================================================================
# G6: append non-serializable row -> TypeError propagates
# ===========================================================================

class TestAppendNonSerializable:
    def test_append_non_serializable_row_raises_typeerror(self, tmp_path, monkeypatch):
        """json.dumps on a non-serializable row raises TypeError and append
        does not catch it."""
        d = tmp_path / "crossvenue"
        monkeypatch.setattr(ccv, "OUT_DIR", d)

        with pytest.raises(TypeError):
            ccv.append([{"a": object()}])


# ===========================================================================
# G7: append OUT_DIR is an existing file -> mkdir raises
# ===========================================================================

class TestAppendOutDirIsFile:
    def test_append_out_dir_existing_file_raises(self, tmp_path, monkeypatch):
        """OUT_DIR pointing at an existing file: mkdir(exist_ok=True) raises
        FileExistsError."""
        fake_file = tmp_path / "crossvenue"
        fake_file.write_text("not a directory")
        monkeypatch.setattr(ccv, "OUT_DIR", fake_file)

        with pytest.raises(FileExistsError):
            ccv.append([{"a": 1}])


# ===========================================================================
# G8: price_sources non-numeric -> TypeError on dispersion
# ===========================================================================

class TestPriceSourcesNonNumeric:
    def test_price_sources_non_numeric_raises_typeerror(self, monkeypatch):
        """max/min on strings succeed but the subtraction raises TypeError,
        propagating out of snapshot()."""
        _patch_spot(monkeypatch, sources={"venueA": "x", "venueB": "y"})
        _patch_event(monkeypatch, ["EVENT1"])
        with pytest.raises(TypeError):
            ccv.snapshot()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
