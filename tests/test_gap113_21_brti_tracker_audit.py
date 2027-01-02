#!/usr/bin/env python3
"""GAP113-21: DRY-only third-pass deep edge audit of brti_tracker.py.

GAP107-03 (second pass) already pins: dataclasses, init/symbols/getters,
median-of-mids spot and running average, cross-venue deviation bps (incl.
spot == 0 -> 0), staleness flag (including the MAX_VENUE_AGE == boundary),
record_settlement error math and its division-by-zero, get_error_stats
MAE/RMSE/by_hour/empty/case-insensitive, get_proxy copy isolation (list-level),
export_error_report early return and an OSError path, singleton semantics,
start/stop lifecycle, single/even venue medians, and the timestamp conversion.

This pass adds ONLY edges those suites leave open:

* a stale venue is still included in the median and the running average;
  staleness is a flag only - there is no exclusion (gap107 pins the flag,
  not the inclusion).
* a getter returning (price, None) or (None, age) silently drops the venue
  (both must be non-None); the both-None case is covered, the asymmetric
  one is not.
* all venue getters raising -> no proxy is created and no exception escapes.
* the readers get_proxy/get_index_ref/get_spot are case-insensitive (only
  record_settlement/get_error_stats are pinned case-insensitive by gap107).
* record_settlement persists one JSONL record with the exact 7 keys, and a
  failed persist (bad path) still leaves the record in memory (stats count 1).
* export_error_report content: overall stats header, per-symbol and per-hour
  rows with the documented MAE formatting, and the generated timestamp.
* export_error_report with a cwd-relative path: dirname("") -> os.makedirs("")
  raises -> caught -> silent no-op (no file, no exception).
* export_error_report with a non-.jsonl suffix: path.replace(".jsonl", ".md")
  is a no-op, so markdown is written over that same path.
* export_error_report's OSError branch WITH records present. GAP107-03's
  OSError test uses a tracker with no records, so export returns early and
  the except path never runs.
* get_proxy returns a shallow copy: the venues_used list is copied but the
  VenuePrice objects are shared, so mutating one leaks into internal state.
* negative spot -> cross_venue_deviation_bps == 0 (the guard is spot > 0,
  not spot == 0; gap107 only covers all-zero prices).

Pure/mocked fixtures; no live network, keys, services, or production edits.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import brti_tracker as bt


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _getter(price, age=0.5):
    def getter(symbol):
        return price, age
    return getter


def _poll(tracker):
    """Run _poll_and_update synchronously."""
    asyncio.run(tracker._poll_and_update())


def _tracker(symbols=("BTC",), venue_getters=None):
    bt._brti_tracker = None
    if venue_getters is None:
        venue_getters = {"binance": _getter(100000.0), "coinbase": _getter(100100.0)}
    return bt.BRTITracker(symbols=list(symbols), venue_getters=venue_getters)


# ---------------------------------------------------------------------------
# Stale venues are still included (gap107 pins the flag, not the inclusion)
# ---------------------------------------------------------------------------

class TestStaleVenueStillContributes:
    def test_stale_venue_is_flagged_but_still_in_median_and_average(self):
        t = _tracker(venue_getters={
            "fresh": _getter(100000.0, 0.1),
            "stale": _getter(200000.0, 100.0),
        })
        _poll(t)
        p = t.get_proxy("BTC")
        assert p is not None
        assert p.staleness_flag is True
        # 2 venues -> median = (100000 + 200000) / 2; the stale price counts
        assert len(p.venues_used) == 2
        assert p.current_spot == 150000.0
        assert p.current_average == 150000.0


# ---------------------------------------------------------------------------
# Asymmetric None from a getter silently drops the venue
# ---------------------------------------------------------------------------

class TestAsymmetricNoneGetterResult:
    def test_price_with_none_age_and_none_price_with_age_are_skipped(self):
        t = _tracker(venue_getters={
            "good": _getter(100000.0, 0.5),
            "no_age": lambda s: (200000.0, None),
            "no_price": lambda s: (None, 0.5),
        })
        _poll(t)
        p = t.get_proxy("BTC")
        assert p is not None
        assert [v.venue for v in p.venues_used] == ["good"]
        assert p.current_spot == 100000.0


# ---------------------------------------------------------------------------
# All venues failing -> no proxy, no exception
# ---------------------------------------------------------------------------

class TestAllVenuesFailing:
    def test_all_getters_raising_creates_no_proxy(self):
        def boom(symbol):
            raise RuntimeError("down")

        t = _tracker(venue_getters={"a": boom, "b": boom})
        _poll(t)
        assert t.get_proxy("BTC") is None
        assert t.get_index_ref("BTC") is None
        assert t.get_spot("BTC") is None
        assert t.is_healthy() is False


# ---------------------------------------------------------------------------
# Readers are case-insensitive
# ---------------------------------------------------------------------------

class TestReadersCaseInsensitive:
    def test_get_proxy_index_ref_and_spot_lookup_are_case_insensitive(self):
        t = _tracker()
        _poll(t)
        assert t.get_proxy("btc") is not None
        assert t.get_index_ref("bTc") == t.get_index_ref("BTC")
        assert t.get_spot("BTC") == t.get_spot("btc")


# ---------------------------------------------------------------------------
# record_settlement JSONL persistence and its failure mode
# ---------------------------------------------------------------------------

class TestSettlementPersist:
    def test_record_settlement_persists_exact_jsonl_record(self, tmp_path, monkeypatch):
        path = tmp_path / "proxy_error.jsonl"
        monkeypatch.setattr(bt, "INDEX_PROXY_ERROR_PATH", str(path))
        t = _tracker()
        _poll(t)
        avg = t.get_index_ref("BTC")
        settlement = avg * 1.01
        t.record_settlement("BTC", settlement, minutes_to_expiry=7.5)

        lines = path.read_text().splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert set(rec) == {
            "timestamp", "symbol", "proxy_average", "settlement_value",
            "error_bps", "hour_of_day", "minutes_to_expiry",
        }
        assert rec["symbol"] == "BTC"
        assert rec["minutes_to_expiry"] == 7.5
        assert rec["proxy_average"] == pytest.approx(avg)
        assert rec["settlement_value"] == pytest.approx(settlement)
        assert rec["error_bps"] == pytest.approx(((avg - settlement) / settlement) * 10000)
        assert t.get_error_stats("BTC")["count"] == 1

    def test_failed_persist_still_keeps_record_in_memory(self, tmp_path, monkeypatch):
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        monkeypatch.setattr(
            bt, "INDEX_PROXY_ERROR_PATH", str(blocker / "proxy_error.jsonl")
        )
        t = _tracker()
        _poll(t)
        # The JSONL write fails (blocker is a file), but the record must
        # still be appended to the in-memory list and returned by stats.
        t.record_settlement("BTC", t.get_index_ref("BTC") * 1.01)
        assert t.get_error_stats("BTC")["count"] == 1


# ---------------------------------------------------------------------------
# export_error_report content (headers, per-symbol, per-hour rows)
# ---------------------------------------------------------------------------

class TestExportContent:
    def test_export_writes_headers_and_symbol_hour_rows(self, tmp_path, monkeypatch):
        path = tmp_path / "proxy_error.jsonl"
        monkeypatch.setattr(bt, "INDEX_PROXY_ERROR_PATH", str(path))
        fixed_hour = time.struct_time((2027, 1, 2, 3, 0, 0, 0, 2, 0))
        monkeypatch.setattr(bt.time, "gmtime", lambda *a, **k: fixed_hour)

        t = _tracker(symbols=("BTC", "ETH"))
        _poll(t)
        avg_btc = t.get_index_ref("BTC")
        avg_eth = t.get_index_ref("ETH")
        t.record_settlement("BTC", avg_btc * 1.01)
        t.record_settlement("ETH", avg_eth * 0.99)

        md = tmp_path / "proxy_error.md"
        t.export_error_report(str(path))
        text = md.read_text()

        assert text.startswith("# BRTI Proxy vs Settlement Error Report")
        assert "## Overall Statistics" in text
        assert "## By Symbol" in text
        assert "## By Hour (UTC)" in text
        assert "2027-01-02 03:00:00 UTC" in text

        err_btc = ((avg_btc - avg_btc * 1.01) / (avg_btc * 1.01)) * 10000
        err_eth = ((avg_eth - avg_eth * 0.99) / (avg_eth * 0.99)) * 10000
        expected_mae = (abs(err_btc) + abs(err_eth)) / 2

        assert f"| BTC | 1 | {abs(err_btc):.2f} |" in text
        assert f"| ETH | 1 | {abs(err_eth):.2f} |" in text
        assert f"| 03:00 | 2 | {expected_mae:.2f} |" in text


# ---------------------------------------------------------------------------
# export_error_report path edge cases
# ---------------------------------------------------------------------------

class TestExportPathEdges:
    def test_export_bare_relative_filename_is_silent_noop(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(bt, "INDEX_PROXY_ERROR_PATH", str(tmp_path / "real.jsonl"))
        t = _tracker()
        _poll(t)
        t.record_settlement("BTC", t.get_index_ref("BTC") * 1.01)

        # dirname("relative.md") == "" -> os.makedirs("") raises -> the
        # except swallows it: no file, no exception.
        t.export_error_report("relative.jsonl")
        assert not (tmp_path / "relative.md").exists()
        assert not (tmp_path / "relative.jsonl").exists()

    def test_export_non_jsonl_suffix_writes_markdown_over_the_same_path(self, tmp_path, monkeypatch):
        path = tmp_path / "report.txt"
        monkeypatch.setattr(bt, "INDEX_PROXY_ERROR_PATH", str(path))
        t = _tracker()
        _poll(t)
        t.record_settlement("BTC", t.get_index_ref("BTC") * 1.01)

        # path.replace(".jsonl", ".md") is a no-op without that suffix, so the
        # markdown is written over report.txt itself.
        t.export_error_report(str(path))
        assert path.read_text().startswith("# BRTI Proxy vs Settlement Error Report")


class TestExportOSErrorWithRecords:
    def test_export_oserror_with_records_is_caught(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        t = _tracker()
        _poll(t)
        t.record_settlement("BTC", t.get_index_ref("BTC") * 1.01)

        # md path = blocker/proxy_error.md; os.makedirs(blocker) raises
        # FileExistsError because blocker is a file. GAP107-03's OSError test
        # had no records and returned before reaching this branch.
        t.export_error_report(str(blocker / "proxy_error.jsonl"))
        assert not (blocker / "proxy_error.md").exists()


# ---------------------------------------------------------------------------
# get_proxy is a shallow copy: VenuePrice objects are shared
# ---------------------------------------------------------------------------

class TestShallowCopy:
    def test_get_proxy_copy_shares_venueprice_objects(self):
        t = _tracker()
        _poll(t)
        copy1 = t.get_proxy("BTC")
        original = copy1.venues_used[0].price
        copy1.venues_used[0].price = 1.0
        copy2 = t.get_proxy("BTC")
        # The list is copied but the VenuePrice instances are not, so the
        # mutation leaks into the internal proxy's venues_used.
        assert copy2.venues_used[0].price == 1.0
        assert original != 1.0


# ---------------------------------------------------------------------------
# Negative spot -> deviation 0 (guard is spot > 0, not spot == 0)
# ---------------------------------------------------------------------------

class TestNegativeSpot:
    def test_deviation_zero_when_spot_negative(self):
        t = _tracker(venue_getters={"v1": _getter(-100.0, 0.5),
                                   "v2": _getter(-300.0, 0.5)})
        _poll(t)
        p = t.get_proxy("BTC")
        assert p.current_spot == -200.0
        assert p.cross_venue_deviation_bps == 0.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])