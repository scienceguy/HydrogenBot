#!/usr/bin/env python3
"""GAP100-17: Unit tests for tools/honest_fill_simulator.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(ack_latency_ms, expiry_ms_from_ticker, load_book, load_trades, find_entry,
attribute_book_decrease) plus supporting symbols (_mid_micro, simulate_entry,
decay_curve, fill_asymmetry, run) and module constants.
"""

import datetime
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import honest_fill_simulator as fs  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_default_ack_ms(self):
        assert fs.DEFAULT_ACK_MS == 20.0

    def test_default_band(self):
        assert fs.DEFAULT_BAND == (70.0, 85.0)

    def test_default_tte_min(self):
        assert fs.DEFAULT_TTE_MIN == 120.0

    def test_default_order_size(self):
        assert fs.DEFAULT_ORDER_SIZE == 25.0

    def test_horizons(self):
        assert fs.HORIZONS_S == (1.0, 5.0, 30.0, 60.0)

    def test_kalshi_api(self):
        assert fs.KALSHI_API == "https://api.elections.kalshi.com/trade-api/v2/markets/"

    def test_ack_env(self):
        assert fs.ACK_ENV == "HONEST_FILL_ACK_LATENCY_MS"

    def test_ticker_re(self):
        # Format: KX<ASSET>15M-YYMONDDHHMM-SS  (SS = 2 digits)
        assert fs.TICKER_RE.match("KXBTC15M-26NOV052100-00") is not None
        assert fs.TICKER_RE.match("KXETH15M-26DEC312359-59") is not None
        assert fs.TICKER_RE.match("KXBTC15M-26NOV0521") is None   # missing -SS
        assert fs.TICKER_RE.match("KXBTC15M-26NOV052100-000") is None  # 3 digit SS


# =====================================================================
# ack_latency_ms (named target)
# =====================================================================

class TestAckLatencyMs:
    def test_default(self):
        assert fs.ack_latency_ms() == 20.0

    def test_explicit_value(self):
        assert fs.ack_latency_ms(env={"HONEST_FILL_ACK_LATENCY_MS": "50"}) == 50.0

    def test_empty_string(self):
        assert fs.ack_latency_ms(env={"HONEST_FILL_ACK_LATENCY_MS": ""}) == 20.0

    def test_invalid_value(self):
        assert fs.ack_latency_ms(env={"HONEST_FILL_ACK_LATENCY_MS": "abc"}) == 20.0

    def test_negative_value(self):
        assert fs.ack_latency_ms(env={"HONEST_FILL_ACK_LATENCY_MS": "-5"}) == 20.0


# =====================================================================
# expiry_ms_from_ticker (named target)
# =====================================================================

class TestExpiryMsFromTicker:
    def test_basic(self):
        # KXBTC15M-26NOV052100-00 -> 2026-11-05 21:00 ET
        ms = fs.expiry_ms_from_ticker("KXBTC15M-26NOV052100-00")
        assert ms is not None
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        dt = datetime.datetime(2026, 11, 5, 21, 0, 0, tzinfo=et)
        assert ms == int(dt.timestamp() * 1000)

    def test_december(self):
        # KXETH15M-26DEC312359-00 -> 2026-12-31 23:59:00 ET
        # (seconds field is ignored by the parser; defaults to 0)
        ms = fs.expiry_ms_from_ticker("KXETH15M-26DEC312359-00")
        assert ms is not None
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        dt = datetime.datetime(2026, 12, 31, 23, 59, 0, tzinfo=et)
        assert ms == int(dt.timestamp() * 1000)

    def test_none(self):
        assert fs.expiry_ms_from_ticker("") is None
        assert fs.expiry_ms_from_ticker(None) is None

    def test_invalid_month(self):
        assert fs.expiry_ms_from_ticker("KXBTC15M-26XX052100-00") is None

    def test_invalid_day(self):
        assert fs.expiry_ms_from_ticker("KXBTC15M-26NOV992100-00") is None


# =====================================================================
# load_book
# =====================================================================

class TestLoadBook:
    def test_basic(self, tmp_path):
        p = tmp_path / "book.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","yes_bid":100.0,"yes_bid_size":10.0,"yes_ask":101.0,"yes_ask_size":5.0,"ts":1731234567000}\n'
            '{"ticker":"KXBTC15M","yes_bid":99.0,"yes_bid_size":20.0,"yes_ask":99.50,"yes_ask_size":15.0,"ts":1731234568000}\n'
        )
        books = fs.load_book(str(p))
        assert "KXBTC15M" in books
        events = books["KXBTC15M"]
        assert len(events) == 2
        assert events[0] == (1731234567000, 100.0, 10.0, 101.0, 5.0)
        assert events[1] == (1731234568000, 99.0, 20.0, 99.50, 15.0)

    def test_empty(self):
        books = fs.load_book([])
        assert books == {}

    def test_missing_bid_skipped(self, tmp_path):
        p = tmp_path / "book.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","yes_bid":100.0,"yes_bid_size":10.0,"ts":1731234567000}\n'
            '{"ticker":"KXBTC15M","yes_ask":101.0,"yes_ask_size":5.0,"ts":1731234568000}\n'
        )
        books = fs.load_book(str(p))
        assert "KXBTC15M" in books
        assert len(books["KXBTC15M"]) == 1  # only first row has bid

    def test_missing_ask_preserved(self, tmp_path):
        p = tmp_path / "book.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","yes_bid":100.0,"yes_bid_size":10.0,"ts":1731234567000}\n'
        )
        books = fs.load_book(str(p))
        events = books["KXBTC15M"]
        assert events[0][3] is None  # ask

    def test_sorted_by_ts(self, tmp_path):
        p = tmp_path / "book.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","yes_bid":100.0,"yes_bid_size":10.0,"ts":1731234568000}\n'
            '{"ticker":"KXBTC15M","yes_bid":99.0,"yes_bid_size":20.0,"ts":1731234567000}\n'
        )
        books = fs.load_book(str(p))
        events = books["KXBTC15M"]
        assert events[0][0] == 1731234567000
        assert events[1][0] == 1731234568000


# =====================================================================
# load_trades
# =====================================================================

class TestLoadTrades:
    def test_basic(self, tmp_path):
        p = tmp_path / "trades.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","price":99.50,"size":5.0,"side":"yes","ts":1731234567000}\n'
            '{"ticker":"KXBTC15M","price":99.25,"size":3.0,"side":"no","ts":1731234568000}\n'
        )
        trades = fs.load_trades(str(p))
        assert "KXBTC15M" in trades
        events = trades["KXBTC15M"]
        assert len(events) == 2
        assert events[0] == (1731234567000, 99.50, 5.0)  # yes side: price stays
        assert events[1] == (1731234568000, 100.0 - 99.25, 3.0)  # no side: yes-equiv price

    def test_empty(self):
        trades = fs.load_trades([])
        assert trades == {}

    def test_missing_fields_skipped(self, tmp_path):
        p = tmp_path / "trades.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","price":100.0,"size":10.0}\n'  # no side
            '{"ticker":"KXBTC15M","price":99.0,"size":5.0,"side":"yes","ts":1731234567000}\n'
        )
        trades = fs.load_trades(str(p))
        assert len(trades["KXBTC15M"]) == 1


# =====================================================================
# find_entry (named target)
# =====================================================================

class TestFindEntry:
    def test_basic(self):
        # bids 75 and 80 are both in band [70, 85]; TTE ~2 years >> 120s
        events = [
            (1731234567000, 75.0, 10.0, 76.0, 5.0),   # bid 75, in band
            (1731234568000, 80.0, 20.0, 81.0, 15.0),  # bid 80, in band
        ]
        result = fs.find_entry(events, "KXBTC15M-26NOV052100-00")
        assert result is not None
        idx, limit, q0, t0 = result
        assert limit == 75.0
        assert q0 == 10.0

    def test_out_of_band(self):
        events = [
            (1731234567000, 60.0, 10.0, 61.0, 5.0),   # bid 60 below band
            (1731234568000, 90.0, 20.0, 91.0, 15.0),  # bid 90 above band
        ]
        result = fs.find_entry(events, "KXBTC15M-26NOV052100-00")
        assert result is None

    def test_zero_depth_skipped(self):
        events = [
            (1731234567000, 75.0, 0.0, 76.0, 5.0),    # bid 75 but depth 0
            (1731234568000, 80.0, 20.0, 81.0, 15.0),  # bid 80 ok
        ]
        result = fs.find_entry(events, "KXBTC15M-26NOV052100-00")
        assert result is not None
        assert result[1] == 80.0  # skips first, takes second

    def test_invalid_ticker(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        result = fs.find_entry(events, "INVALID_TICKER")
        assert result is None

    def test_no_ticker(self):
        result = fs.find_entry([], "")
        assert result is None


# =====================================================================
# attribute_book_decrease (named target)
# =====================================================================

class TestAttributeBookDecrease:
    def test_basic_decrease(self):
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=50.0, new_sz=30.0, printed_vol=5.0, phi=0.0
        )
        assert q_ahead == 100.0
        assert advance == 0.0
        assert note == "behind"

    def test_phi_zero_no_advance(self):
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=50.0, new_sz=30.0, printed_vol=5.0, phi=0.0
        )
        assert q_ahead == 100.0
        assert advance == 0.0

    def test_phi_one_advances(self):
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=50.0, new_sz=30.0, printed_vol=5.0, phi=1.0
        )
        # d = 20, P = 5, advance = 1.0 * max(20 - 5, 0) = 15
        assert q_ahead == 85.0
        assert advance == 15.0
        assert note == "ahead"

    def test_increase_no_advance(self):
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=30.0, new_sz=50.0, printed_vol=5.0, phi=1.0
        )
        assert q_ahead == 100.0
        assert advance == 0.0
        assert note == "behind"

    def test_clamped_phi(self):
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=50.0, new_sz=30.0, printed_vol=5.0, phi=2.0
        )
        assert q_ahead == 85.0  # clamped to 1.0

    def test_negative_phi(self):
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=50.0, new_sz=30.0, printed_vol=5.0, phi=-1.0
        )
        assert q_ahead == 100.0  # clamped to 0.0

    def test_printed_vol_covers_decrease(self):
        # P >= d -> no residual advance
        q_ahead, advance, note = fs.attribute_book_decrease(
            q_ahead=100.0, old_sz=50.0, new_sz=30.0, printed_vol=25.0, phi=1.0
        )
        assert q_ahead == 100.0
        assert advance == 0.0


# =====================================================================
# _mid_micro
# =====================================================================

class TestMidMicro:
    def test_basic(self):
        mid, micro = fs._mid_micro(100.0, 10.0, 101.0, 10.0)
        assert mid == 100.5
        assert micro == 100.5  # (100*10 + 101*10) / 20 = 100.5

    def test_bid_only(self):
        mid, micro = fs._mid_micro(100.0, 10.0, None, 10.0)
        assert mid is None
        assert micro is None

    def test_zero_bid_size(self):
        mid, micro = fs._mid_micro(100.0, 0.0, 101.0, 10.0)
        assert mid == 100.5
        assert micro == 100.0  # (100*10 + 101*0) / 10 = 100.0

    def test_zero_denom(self):
        mid, micro = fs._mid_micro(100.0, 0.0, 101.0, 0.0)
        assert mid == 100.5
        assert micro == 100.5  # denom <= 0 -> micro = mid


# =====================================================================
# simulate_entry
# =====================================================================

class TestSimulateEntry:
    def test_no_fill_empty_trades(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        trades = []
        fetch = MagicMock(return_value="yes")
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=fetch)
        assert row["filled"] is False
        assert row["fill_ts_ms"] is None
        # Not filled -> early return before fetch is called -> result stays None
        assert row["result"] is None
        assert row["expiry_payout_c"] is None
        assert row["expiry_pnl_c"] is None

    def test_fill_on_large_print(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        # q0=10, order_size=25 -> need vol > 35 to fill
        trades = [(1731234567100, 70.0, 40.0)]  # price <= limit, size 40 > 35
        fetch = MagicMock(return_value="yes")
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=fetch)
        assert row["filled"] is True
        assert row["fill_ts_ms"] == 1731234567100
        assert row["fill_price_c"] == 75.0

    def test_no_fill_small_print(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        # q0=10, order_size=25 -> need vol > 35; size 20 is not enough
        trades = [(1731234567100, 70.0, 20.0)]
        fetch = MagicMock(return_value="yes")
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=fetch)
        assert row["filled"] is False
        assert row["consumed_at_fill"] == 20.0

    def test_price_above_limit_not_consumed(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        # price 80 > limit 75: does not touch our queue
        trades = [(1731234567100, 80.0, 100.0)]
        fetch = MagicMock(return_value="yes")
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=fetch)
        assert row["filled"] is False

    def test_before_ack_not_consumed(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        # ack default 20ms -> t_enter = t0 + 20; print at t0+10 is before ack
        trades = [(1731234567010, 70.0, 100.0)]
        fetch = MagicMock(return_value="yes")
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=fetch)
        assert row["filled"] is False

    def test_ack_override(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        # ack_ms=0 -> t_enter = t0; print at t0+10 is after join
        trades = [(1731234567010, 70.0, 100.0)]
        fetch = MagicMock(return_value="yes")
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=fetch, ack_ms=0)
        assert row["filled"] is True

    def test_no_fetch(self):
        events = [(1731234567000, 75.0, 10.0, 76.0, 5.0)]
        entry = (0, 75.0, 10.0, 1731234567000)
        trades = []
        row = fs.simulate_entry("KXBTC15M-26NOV052100-00", events, trades, entry,
                                order_size=25.0, fetch=None)
        assert row["filled"] is False
        assert row["result"] is None
        assert row["expiry_payout_c"] is None


# =====================================================================
# decay_curve
# =====================================================================

class TestDecayCurve:
    def test_empty(self):
        result = fs.decay_curve([])
        assert result == {}

    def test_with_fills(self):
        rows = []
        for cls in ("informed_sweep", "noise"):
            for h in fs.HORIZONS_S:
                pass  # build rows below
        rows = [
            {"filled": True, "fill_class": "informed_sweep",
             "mid_markout_1s_c": 1.0, "micro_markout_1s_c": 0.5,
             "mid_markout_5s_c": 2.0, "micro_markout_5s_c": 1.0,
             "mid_markout_30s_c": 3.0, "micro_markout_30s_c": 1.5,
             "mid_markout_60s_c": 4.0, "micro_markout_60s_c": 2.0,
             "expiry_pnl_c": 5.0},
            {"filled": True, "fill_class": "noise",
             "mid_markout_1s_c": 2.0, "micro_markout_1s_c": 1.0,
             "mid_markout_5s_c": 1.0, "micro_markout_5s_c": 0.5,
             "mid_markout_30s_c": 0.0, "micro_markout_30s_c": 0.0,
             "mid_markout_60s_c": -1.0, "micro_markout_60s_c": -0.5,
             "expiry_pnl_c": -2.0},
        ]
        result = fs.decay_curve(rows)
        assert "informed_sweep" in result
        assert "noise" in result
        assert "unknown" not in result  # no unknown fills
        assert result["informed_sweep"]["n"] == 1
        assert result["noise"]["n"] == 1
        assert result["informed_sweep"]["mid_1s_c"] == 1.0
        assert result["noise"]["hold_expiry_mean_pnl_c"] == -2.0


# =====================================================================
# fill_asymmetry
# =====================================================================

class TestFillAsymmetry:
    def test_basic(self):
        rows = [
            {"result": "yes", "filled": True},
            {"result": "yes", "filled": True},
            {"result": "no", "filled": True},
            {"result": "no", "filled": False},
        ]
        result = fs.fill_asymmetry(rows)
        assert result is not None
        assert result["n_win"] == 2
        assert result["n_lose"] == 2
        assert result["fill_rate_winner"] == 1.0
        assert result["fill_rate_loser"] == 0.5
        assert result["asymmetry"] == -0.5

    def test_no_wins(self):
        rows = [
            {"result": "no", "filled": True},
            {"result": "no", "filled": False},
        ]
        assert fs.fill_asymmetry(rows) is None

    def test_no_losses(self):
        rows = [
            {"result": "yes", "filled": True},
            {"result": "yes", "filled": False},
        ]
        assert fs.fill_asymmetry(rows) is None


# =====================================================================
# run
# =====================================================================

class TestRun:
    def test_empty(self):
        rows, summary = fs.run([], [])
        assert rows == []
        assert summary["markets_scanned"] == 0
        assert summary["entries_simulated"] == 0
        assert summary["fills"] == 0
        assert summary["fill_rate"] is None

    def test_no_entries(self, tmp_path):
        # book with out-of-band bids -> no entries
        p = tmp_path / "book.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M","yes_bid":60.0,"yes_bid_size":10.0,"ts":1731234567000}\n'
        )
        t = tmp_path / "trades.jsonl"
        t.write_text("")
        rows, summary = fs.run([str(p)], [str(t)], fetch_results=False)
        assert summary["markets_scanned"] == 1
        assert summary["entries_simulated"] == 0
        assert summary["fills"] == 0
