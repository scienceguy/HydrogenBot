#!/usr/bin/env python3
"""GAP105-13 DRY-only SECOND-PASS edge audit: tests/test_gap105_13_gap105_paper_trades_second_pass.py

Target scope: scripts/paper_trades.py
Locked path: tests/test_gap105_13_gap105_paper_trades_second_pass.py

Existing suites and what they already pin (not duplicated here):
- tests/test_paper_trades.py: taker win/loss, unsettled unrealized, maker fill
  at 0.925 vs resting 0.93, rule filters (incl. a 0.20 spread reject and
  minutes 13.0/8.0), unaffordable/halted drops, daily-ladder exclusion,
  fractional sizing, minutes_elapsed vs the sweeps column, index-priced
  entry, rows without index coverage, default asset column.
- tests/test_gap61_13_gap61_paper_trades.py: minutes_elapsed basic/full/half,
  load_index_ticks basic/empty/no-asset, index_spot_at basic/tolerance/empty,
  maker_fill basic (ask == resting fills) and no_fill (single row), simulate
  in maker mode.
- tests/test_gap102_20_gap102_paper_trades.py: minutes_elapsed zero/full/7.5/
  5.5/-1, load_index_ticks loads/groups/missing asset/empty/sorts,
  index_spot_at exact/before/after/outside-tol/missing asset/default/empty
  dict/empty array, row_fair feed/no-index-price, row_ts parse/unix/
  microseconds, quote missing bid/ask/mid/venue/None/zero-mid, MAX_SPREAD
  constant, main mode/venue/settle validation.

Gaps this second-pass file fills (all new):
1. Boundaries: entry_row MAX_SPREAD exactly 0.08 accepted vs 0.0801 rejected
   with a gate-passing row (existing suites only reject a 0.20 spread);
   minute-window edges at the banker's-rounding .5 boundaries (12.5 rejected
   vs 12.49 accepted; 9.5 rejected as minute 6 while a floor implementation
   would admit it as 5, vs 9.51 accepted; 11.5 -> 4 and 10.5 -> 4 accepted).
2. maker_fill: 1e-7 above resting does not fill (the 1e-12 tolerance
   boundary), a no-quote row between entry and fill is skipped, an
   equal-timestamp row does not fill (existing basic/no-fill do not cover
   these; the equality case is already pinned by test_maker_fill_basic).
3. Malformed inputs / exception paths: row_ts and entry_row with a bad ts
   raise ValueError; minutes_elapsed raises ValueError on non-numeric input
   but coerces numeric strings; load_index_ticks raises JSONDecodeError /
   KeyError / ValueError on malformed lines; quote coerces numeric strings;
   settle_api is untested by every existing suite (mocked success params,
   empty markets, missing floor_strike, request-error propagation).
4. Config defaults / CLI: main's default rule (band 85-99, minutes 3-5,
   gate 3.0, pct 0.08, dd_halt 0.25), default balance 10.34, default
   maker_offset 0.01 observed through a maker fill price, --settle none
   leaving balance/realized untouched and marking the trade unsettled in the
   ledger, one ledger line per trade, a malformed input line raising
   JSONDecodeError, and a missing --index-spot file raising FileNotFoundError.
5. Module gaps PINNED (xfail strict=False, not fixed; the production fix
   belongs to the tool owner / orchestrator): a NaN fair passes the entry
   gate (every NaN comparison is false) and books a trade; a NaN bid with a
   finite ask is accepted as a book; a window whose LAST row has no venue
   quote crashes simulate with TypeError on the unrealized mark after the
   trade was booked.
6. Reporting edge: a single-trade summary reports days_observed 0.0 and
   daily_rate 0.0 (one observation cannot be annualized) -- documented, not
   a defect.
7. index_spot_at tie within tolerance picks the earlier tick (deterministic
   boundary).
8. cache/TTL: N/A -- paper_trades.py has no cache or TTL path; every call
   recomputes from the rows list, so that directive category has no gap.

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import math
import sys
from datetime import datetime, timedelta, timezone

import pytest

import scripts.paper_trades as pt


T0 = datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc)
EV = "KXBTC15M-26NOV220000"


def cfg(**over):
    base = dict(mode="taker", venue="kalshi", balance=100.0, pct=0.08,
                band_lo=85.0, band_hi=99.0, min_m=3, max_m=5, gate=3.0,
                maker_offset=0.01, dd_halt=0.25)
    base.update(over)
    return argparse.Namespace(**base)


def row(off=0, bid=0.89, ask=0.90, fair=0.94, ml=11.0, event=EV,
        omit_quote=False, **extra):
    r = {"ts": (T0 + timedelta(seconds=off)).isoformat(),
         "asset": "BTC", "event": event, "slug": "",
         "minutes_left": ml, "strike": 60000.0, "fair": fair,
         "sigma_min": 0.0004, "spot": 60000.0}
    if not omit_quote:
        mid = ((bid + ask) / 2.0
               if math.isfinite(bid) and math.isfinite(ask) else 0.895)
        r.update({"kalshi_bid": bid, "kalshi_ask": ask, "kalshi": mid})
    r.update(extra)
    return r


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


# ===========================================================================
# 1. entry_row boundaries
# ===========================================================================

class TestEntryBoundaries:
    def test_max_spread_exact_is_accepted(self):
        # spread == MAX_SPREAD is not ">" so it is a valid book
        assert pt.entry_row([row(bid=0.86, ask=0.94, fair=0.995)], cfg()) is not None

    def test_max_spread_just_over_is_rejected(self):
        assert pt.entry_row([row(bid=0.8599, ask=0.94, fair=0.995)], cfg()) is None

    def test_min_minute_half_even_boundary_rejects(self):
        # 15 - 12.5 = 2.5 -> round half to even -> 2, outside min_m 3
        assert pt.minutes_elapsed(12.5) == 2
        assert pt.entry_row([row(ml=12.5)], cfg()) is None

    def test_min_minute_just_inside_is_accepted(self):
        assert pt.minutes_elapsed(12.49) == 3
        assert pt.entry_row([row(ml=12.49)], cfg()) is not None

    def test_max_minute_half_even_boundary_rejects_what_floor_would_admit(self):
        # 15 - 9.5 = 5.5 -> round half to even -> 6; floor would say 5
        assert pt.minutes_elapsed(9.5) == 6
        assert pt.entry_row([row(ml=9.5)], cfg()) is None

    def test_max_minute_just_inside_is_accepted(self):
        assert pt.minutes_elapsed(9.51) == 5
        assert pt.entry_row([row(ml=9.51)], cfg()) is not None

    def test_half_even_rounds_three_and_a_half_up(self):
        # 15 - 11.5 = 3.5 -> 4 (even); 15 - 10.5 = 4.5 -> 4 (even)
        assert pt.minutes_elapsed(11.5) == 4
        assert pt.minutes_elapsed(10.5) == 4
        assert pt.entry_row([row(ml=11.5)], cfg()) is not None
        assert pt.entry_row([row(ml=10.5)], cfg()) is not None

    def test_entry_skips_unquoted_rows_and_finds_later_qualifying(self):
        rows = [row(0, omit_quote=True), row(60)]
        assert pt.entry_row(rows, cfg()) is rows[1]


# ===========================================================================
# 2. maker_fill tolerance / gap / timestamp boundaries
# ===========================================================================

class TestMakerFillBoundaries:
    def test_tolerance_just_above_resting_does_not_fill(self):
        entry = pt.entry_row([row(0)], cfg(mode="maker"))
        resting = round(0.94 - 0.01, 2)  # 0.93
        later = row(90, ask=resting + 1e-7)
        assert pt.maker_fill([entry, later], entry, resting,
                             cfg(mode="maker")) is None

    def test_no_quote_row_between_entry_and_fill_is_skipped(self):
        entry = pt.entry_row([row(0)], cfg(mode="maker"))
        gapped = row(45, omit_quote=True)
        later = row(90, ask=0.93)
        assert pt.maker_fill([entry, gapped, later], entry, 0.93,
                             cfg(mode="maker")) is later

    def test_equal_timestamp_row_does_not_fill(self):
        entry = pt.entry_row([row(0)], cfg(mode="maker"))
        same_ts = row(0, ask=0.93)
        assert pt.maker_fill([entry, same_ts], entry, 0.93,
                             cfg(mode="maker")) is None


# ===========================================================================
# 3. malformed inputs / exception paths
# ===========================================================================

class TestMalformedInputs:
    def test_row_ts_malformed_raises_value_error(self):
        with pytest.raises(ValueError):
            pt.row_ts({"ts": "not-a-date"})

    def test_entry_row_malformed_ts_raises_value_error(self):
        with pytest.raises(ValueError):
            pt.entry_row([{"ts": "not-a-date", "event": EV}], cfg())

    def test_minutes_elapsed_non_numeric_raises_value_error(self):
        with pytest.raises(ValueError):
            pt.minutes_elapsed("abc")

    def test_minutes_elapsed_coerces_numeric_string(self):
        assert pt.minutes_elapsed("7.5") == 8

    def test_load_index_ticks_malformed_json_raises(self, tmp_path):
        p = tmp_path / "bad.jsonl"
        p.write_text("{not json}\n", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            pt.load_index_ticks(str(p))

    def test_load_index_ticks_missing_time_raises_key_error(self, tmp_path):
        p = tmp_path / "notime.jsonl"
        p.write_text('{"asset": "BTC", "value": 40000.0}\n', encoding="utf-8")
        with pytest.raises(KeyError):
            pt.load_index_ticks(str(p))

    def test_load_index_ticks_non_numeric_value_raises(self, tmp_path):
        p = tmp_path / "nonnum.jsonl"
        p.write_text('{"asset": "BTC", "time": 1000, "value": "abc"}\n',
                     encoding="utf-8")
        with pytest.raises(ValueError):
            pt.load_index_ticks(str(p))

    def test_quote_coerces_numeric_strings(self):
        assert pt.quote({"kalshi_bid": "0.51", "kalshi_ask": "0.52",
                         "kalshi": "0.515"}, "kalshi") == (0.51, 0.52, 0.515)


# ===========================================================================
# 4. row_fair index fallbacks
# ===========================================================================

class TestRowFairIndexFallback:
    def test_prob_above_nan_falls_back_to_feed(self, monkeypatch):
        import binance_feed
        monkeypatch.setattr(binance_feed, "prob_above",
                            lambda *a, **k: float("nan"))
        ticks = {"BTC": [(T0.timestamp(), 60000.0)]}
        fair, source = pt.row_fair(row(0), ticks)
        assert fair == 0.94 and source == "feed"

    def test_index_without_asset_falls_back_to_feed(self):
        ticks = {"ETH": [(T0.timestamp(), 60000.0)]}
        fair, source = pt.row_fair(row(0), ticks)
        assert fair == 0.94 and source == "feed"


# ===========================================================================
# 5. settle_api (mocked; untested by every existing suite)
# ===========================================================================

class TestSettleApiMocked:
    def test_settle_api_reads_result_close_time_strike_and_params(self, monkeypatch):
        import requests
        seen = {}

        def fake_get(url, params=None, timeout=None):
            seen["url"] = url
            seen["params"] = params
            seen["timeout"] = timeout
            return _FakeResponse({"markets": [
                {"result": "yes",
                 "close_time": "2026-11-22T00:15:00Z",
                 "floor_strike": "60000"}]})

        monkeypatch.setattr(requests, "get", fake_get)
        out = pt.settle_api("EV")
        assert out == {"result": "yes",
                       "close_time": "2026-11-22T00:15:00Z",
                       "strike": 60000.0}
        assert seen["url"] == pt.KALSHI_MARKETS_URL
        assert seen["params"] == {"event_ticker": "EV", "limit": 5}
        assert seen["timeout"] == 20

    def test_settle_api_empty_markets_returns_nones(self, monkeypatch):
        import requests
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: _FakeResponse({"markets": []}))
        assert pt.settle_api("EV") == {"result": None, "close_time": None,
                                      "strike": None}

    def test_settle_api_missing_floor_strike_returns_none_strike(self, monkeypatch):
        import requests
        monkeypatch.setattr(
            requests, "get",
            lambda *a, **k: _FakeResponse({"markets": [
                {"result": None, "close_time": None}]}))
        assert pt.settle_api("EV") == {"result": None, "close_time": None,
                                      "strike": None}

    def test_settle_api_propagates_request_errors(self, monkeypatch):
        import requests

        def boom(*a, **k):
            raise RuntimeError("net down")

        monkeypatch.setattr(requests, "get", boom)
        with pytest.raises(RuntimeError):
            pt.settle_api("EV")


# ===========================================================================
# 6. main() CLI defaults and ledger edges
# ===========================================================================

def _run_main(monkeypatch, tmp_path, rows, extra_args=()):
    src = tmp_path / "rows.jsonl"
    src.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    out = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(sys, "argv",
                        ["paper_trades", "--file", str(src),
                         "--out", str(out), *extra_args])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = pt.main()
    return rc, buf.getvalue(), (out.read_text() if out.exists() else "")


class TestMainCliEdges:
    def test_main_defaults_are_printed(self, monkeypatch, tmp_path):
        rc, text, _ = _run_main(monkeypatch, tmp_path, [row(0)],
                               ["--settle", "none"])
        assert rc == 0
        rule_line = next(l for l in text.splitlines() if l.startswith("rule:"))
        rule = ast.literal_eval(rule_line.split("rule: ", 1)[1])
        assert rule == {"band": [85.0, 99.0], "minutes": [3, 5],
                        "gate": 3.0, "mode": "taker", "venue": "kalshi",
                        "pct": 0.08, "dd_halt": 0.25}
        assert "(start 10.34)" in text

    def test_main_settle_none_leaves_balance_and_marks_unsettled(self,
                                                               monkeypatch,
                                                               tmp_path):
        rc, text, ledger = _run_main(monkeypatch, tmp_path, [row(0)],
                                     ["--settle", "none"])
        assert rc == 0
        trade = json.loads(ledger.strip().splitlines()[0])
        assert trade["settled"] is False and trade["result"] is None
        assert trade["realized"] == 0.0
        assert trade["balance_after"] == 10.34
        assert "balance=10.34" in text

    def test_main_maker_default_offset_rests_one_cent_below_fair(self,
                                                               monkeypatch,
                                                               tmp_path):
        rc, _, ledger = _run_main(
            monkeypatch, tmp_path, [row(0), row(90, ask=0.93)],
            ["--mode", "maker", "--settle", "none"])
        assert rc == 0
        trade = json.loads(ledger.strip().splitlines()[0])
        assert trade["mode"] == "maker"
        assert trade["price"] == 0.93  # fair 0.94 - default maker_offset 0.01

    def test_main_writes_one_ledger_line_per_trade(self, monkeypatch, tmp_path):
        rows = [row(0, event="KXBTC15M-26NOV220000"),
                row(0, event="KXBTC15M-26NOV220001"),
                row(0, event="KXBTC15M-26NOV220002")]
        rc, _, ledger = _run_main(monkeypatch, tmp_path, rows,
                                 ["--settle", "none"])
        assert rc == 0
        lines = [json.loads(l) for l in ledger.strip().splitlines()]
        assert len(lines) == 3
        assert {t["event"] for t in lines} == {r["event"] for r in rows}

    def test_main_malformed_input_line_raises_json_decode_error(self,
                                                               monkeypatch,
                                                               tmp_path):
        src = tmp_path / "bad.jsonl"
        src.write_text("{not json}\n", encoding="utf-8")
        monkeypatch.setattr(sys, "argv",
                            ["paper_trades", "--file", str(src),
                             "--out", str(tmp_path / "o.jsonl")])
        with pytest.raises(json.JSONDecodeError):
            pt.main()

    def test_main_missing_index_spot_file_raises_file_not_found(self,
                                                               monkeypatch,
                                                               tmp_path):
        src = tmp_path / "rows.jsonl"
        src.write_text(json.dumps(row(0)) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            sys, "argv",
            ["paper_trades", "--file", str(src),
             "--index-spot", str(tmp_path / "nope.jsonl"),
             "--out", str(tmp_path / "o.jsonl")])
        with pytest.raises(FileNotFoundError):
            pt.main()


# ===========================================================================
# 7. summary reporting edge and index tie
# ===========================================================================

class TestSummaryReportingAndTie:
    def test_single_trade_reports_zero_days_and_zero_daily_rate(self):
        out = pt.simulate([row(0)], cfg(), lambda ev: {"result": "no"})
        assert out["summary"]["entries"] == 1
        assert out["summary"]["trades"] == 1
        # one observation cannot be annualized; the module reports 0.0/0.0
        assert out["summary"]["days_observed"] == 0.0
        assert out["summary"]["daily_rate"] == 0.0

    def test_index_tie_within_tolerance_picks_earlier_tick(self):
        ticks = {"BTC": [(100.0, 40000.0), (200.0, 40100.0)]}
        assert pt.index_spot_at(ticks, "BTC", 150.0, tol=60.0) == 40000.0


# ===========================================================================
# 8. module gaps PINNED (not fixed; fix belongs to the tool owner)
# ===========================================================================

class TestSimulateGapsPins:
    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "tool owner / orchestrator): when the LAST row of a window has no "
        "venue quote, simulate fetches quote(last)[2] for the unrealized mark "
        "and crashes with TypeError: 'NoneType' object is not subscriptable "
        "after the trade was already booked. If this XPASSes the trailing-book "
        "guard is added and the assertions become the contract."))
    def test_simulate_last_row_without_quote_does_not_crash(self):
        out = pt.simulate([row(0), row(90, omit_quote=True)], cfg(),
                          lambda ev: {"result": None})
        assert len(out["trades"]) == 1
        assert out["summary"]["balance"] == 100.0
        assert math.isfinite(out["summary"]["unrealized_pnl"])

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "tool owner / orchestrator): a row whose fair is NaN passes the entry "
        "gate because every NaN comparison is false, so simulate books a trade "
        "with fair=NaN. If this XPASSes the gate rejects non-finite fairs and "
        "the assertion becomes the contract."))
    def test_simulate_rejects_nan_fair(self):
        out = pt.simulate([row(0, fair=float("nan"))], cfg(),
                          lambda ev: {"result": "yes"})
        assert out["trades"] == []

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "tool owner / orchestrator): a NaN bid with a finite ask is accepted "
        "as a book (the spread is NaN and every NaN comparison is false), so "
        "simulate books a fill. If this XPASSes quote/entry rejects "
        "non-finite prices and the assertion becomes the contract."))
    def test_simulate_rejects_nan_bid(self):
        out = pt.simulate([row(0, bid=float("nan"), ask=0.90, kalshi=0.895)],
                          cfg(), lambda ev: {"result": "yes"})
        assert out["trades"] == []