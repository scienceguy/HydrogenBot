#!/usr/bin/env python3
"""GAP103-11 extended audit: signals.py public sizing/signal/BidHistory/WS BBO.

GAP63-08-era and test_gap43_18 / test_ws_momentum_feed / test_signals already
cover the base contracts (TradeSignal fixture, basic BidHistory, basic
record_ws_bbo validity, basic floor_contracts rounding, basic
max_contracts_for_cash). This file extends the six target symbols with edges
those files do not carry:

  platt_scale
    - explicit a/b exact sigmoid formula; config defaults (A/B) read at call
      time and overridden by explicit args; p out of [0,1] clamped; z clamp
      +/-30 saturates to 0.99/0.01; non-finite prob/a/b -> 0.5; non-numeric
      prob -> 0.5; monotonicity in p (a>0) and reversal (a<0); monotone shift
      in b; output bounds hold across a grid.
  TradeSignal
    - is_trade false for PASS, invalid side, zero/negative entry or contracts;
      fractional 0.01 contracts tradeable; NO_ONLY makes YES untradeable while
      NO stays tradeable; aggressive_fill from force_taker or config.
  max_contracts_for_cash
    - 0/negative/fractional cash, unit<1 or 0 or negative clamped to 1.0,
      cap=0 floored to 1, default cap 10000.
  floor_contracts
    - None -> 0.0, cent floor, 0.005 -> 0.0, numeric-string coercion,
      2dp property; PINNED GAP: negative input returns a negative count
      although the docstring says 0 below the 0.01 lot.
  BidHistory
    - price clamp [0,100], stale eviction, per-ticker 1000 cap, total
      ticker cap 200 (last 120), unknown ticker [], momentum single/two/
      three-point OLS/lookback/duplicate timestamps/future/stale,
      PINNED GAP: non-finite value in the window returns nan instead of 0.0
      (nan is truthy); maybe_save 50-call TTL cleanup + disk write,
      force_save write and error swallow, _load 60s TTL vs force, corrupt
      JSON -> empty, missing file -> empty.
  record_ws_bbo
    - yes-only / no-only tracking, price bounds 1/99 accepted and 0/100
      rejected, bool price rejected, 1.0s boundary inclusive vs 1.0001s
      stale, non-numeric observed_at rejected, numeric string coerced,
      float price truncated to int, both None rejected.

DRY-only: pure/mocked fixtures, tmp_path ledgers, no network/keys/services,
no production source edits.
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import signals  # noqa: E402
import config  # noqa: E402


def _bh(now: float = 1000.0) -> "signals.BidHistory":
    """A BidHistory that will not touch disk (loaded_at != 0)."""
    bh = signals.BidHistory()
    bh._bid_hist_loaded_at = now
    return bh


def _hist_file(bh: signals.BidHistory) -> Path:
    return bh._bid_hist_file()


# ---------------------------------------------------------------------------
# platt_scale
# ---------------------------------------------------------------------------


class TestPlattScaleExtended:
    def test_explicit_ab_matches_sigmoid_formula(self):
        p, a, b = 0.3, 1.7, -0.4
        z = a * math.log(p / (1.0 - p)) + b
        expected = 1.0 / (1.0 + math.exp(-z))
        assert signals.platt_scale(p, a=a, b=b) == pytest.approx(expected)

    def test_config_defaults_used_when_a_b_none(self, monkeypatch):
        monkeypatch.setattr(config, "PLATT_CALIBRATION_A", 2.0)
        monkeypatch.setattr(config, "PLATT_CALIBRATION_B", 0.5)
        # sigmoid(2*logit(0.5) + 0.5) = sigmoid(0.5)
        assert signals.platt_scale(0.5) == pytest.approx(0.6224593312018546)

    def test_explicit_ab_override_config(self, monkeypatch):
        monkeypatch.setattr(config, "PLATT_CALIBRATION_A", 2.0)
        monkeypatch.setattr(config, "PLATT_CALIBRATION_B", 0.5)
        assert signals.platt_scale(0.5, a=1.0, b=0.0) == pytest.approx(0.5)

    @pytest.mark.parametrize("p,expected", [(-0.5, 0.01), (1.5, 0.99),
                                           (0.0, 0.01), (1.0, 0.99)])
    def test_probability_clamped_to_unit_interval(self, p, expected):
        assert signals.platt_scale(p, a=1.0, b=0.0) == pytest.approx(expected)

    def test_z_clamp_saturates(self):
        assert signals.platt_scale(0.9, a=1000.0, b=0.0) == pytest.approx(0.99)
        assert signals.platt_scale(0.1, a=1000.0, b=0.0) == pytest.approx(0.01)
        assert signals.platt_scale(0.5, a=1000.0, b=1000.0) == pytest.approx(
            0.99)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"),
                                    float("-inf")])
    def test_non_finite_probability_returns_half(self, bad):
        assert signals.platt_scale(bad, a=1.0, b=0.0) == 0.5

    @pytest.mark.parametrize("kwargs", [
        {"a": float("nan")}, {"a": float("inf")}, {"b": float("nan")},
        {"b": float("inf")},
    ])
    def test_non_finite_ab_returns_half(self, kwargs):
        assert signals.platt_scale(0.5, **kwargs) == 0.5

    @pytest.mark.parametrize("bad", [None, "abc", object(), [0.5], {}])
    def test_non_numeric_probability_returns_half(self, bad):
        assert signals.platt_scale(bad, a=1.0, b=0.0) == 0.5

    def test_monotone_in_p_for_positive_a(self):
        probs = [0.01, 0.1, 0.3, 0.5, 0.7, 0.8]  # stay clear of the 0.99 output clamp
        out = [signals.platt_scale(p, a=2.0, b=0.3) for p in probs]
        assert out == sorted(out)
        assert len(set(out)) == len(out)

    def test_reversed_for_negative_a(self):
        assert signals.platt_scale(0.2, a=-2.0, b=0.0) > signals.platt_scale(
            0.8, a=-2.0, b=0.0)

    def test_shift_in_b_is_monotone(self):
        assert signals.platt_scale(0.5, a=1.5, b=0.0) < signals.platt_scale(
            0.5, a=1.5, b=1.0)

    def test_bounds_hold_across_grid(self):
        for p in (0.0, 1e-9, 0.001, 0.1, 0.5, 0.9, 0.999, 1 - 1e-9, 1.0):
            for a in (-5.0, -1.0, 0.0, 1.0, 5.0):
                for b in (-5.0, 0.0, 5.0):
                    out = signals.platt_scale(p, a=a, b=b)
                    assert math.isfinite(out)
                    assert 0.01 <= out <= 0.99

    def test_numeric_string_probability_coerced(self):
        assert signals.platt_scale("0.5", a=1.0, b=0.0) == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# TradeSignal.is_trade / aggressive_fill
# ---------------------------------------------------------------------------


def _signal(**kwargs):
    base = dict(direction="YES", side="yes", entry_price=50, contracts=1.0,
                dollar_risk=50.0, reason="test", market=None)
    base.update(kwargs)
    return signals.TradeSignal(**base)


class TestTradeSignalIsTrade:
    def test_valid_yes_and_no_are_trades(self):
        assert _signal(side="yes").is_trade is True
        assert _signal(side="no").is_trade is True

    def test_pass_is_not_a_trade(self):
        assert _signal(direction="PASS", side="yes").is_trade is False

    @pytest.mark.parametrize("side", ["maybe", ""])
    def test_invalid_side_is_not_a_trade(self, side):
        assert _signal(side=side).is_trade is False

    @pytest.mark.parametrize("kwargs", [
        {"entry_price": 0},
        {"entry_price": -1},
        {"contracts": 0},
        {"contracts": -1.0},
        {"entry_price": 0, "contracts": 0},
    ])
    def test_non_positive_size_is_not_a_trade(self, kwargs):
        assert _signal(**kwargs).is_trade is False

    def test_fractional_minimum_contracts_is_a_trade(self):
        assert _signal(entry_price=1, contracts=0.01).is_trade is True

    def test_no_only_makes_yes_untradeable(self, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", True)
        assert _signal(side="yes").is_trade is False
        assert _signal(side="no").is_trade is True

    def test_no_only_off_allows_yes(self, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", False)
        assert _signal(side="yes").is_trade is True

    def test_aggressive_fill_from_force_taker(self, monkeypatch):
        monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
        assert _signal(force_taker=True).aggressive_fill is True
        assert _signal(force_taker=False).aggressive_fill is False

    def test_aggressive_fill_from_config(self, monkeypatch):
        monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
        assert _signal(force_taker=False).aggressive_fill is True


class TestTradeSignalDefaults:
    def test_default_fields(self):
        sig = _signal()
        assert sig.strength == 0.0
        assert sig.confidence == 1.0
        assert sig.win_prob == 0.5
        assert sig.edge is None
        assert sig.kl_symmetric is None
        assert sig.kl_arb_flag is False
        assert sig.kl_watch_flag is False
        assert sig.kl_kalshi_mid is None
        assert sig.kl_poly_mid is None
        assert sig.kl_strike is None
        assert sig.force_taker is False

    def test_is_trade_is_a_property_returning_bool(self):
        assert _signal().is_trade is True
        assert isinstance(_signal(side="maybe").is_trade, bool)


# ---------------------------------------------------------------------------
# max_contracts_for_cash
# ---------------------------------------------------------------------------


class TestMaxContractsForCash:
    def test_defaults_unit_and_cap(self, monkeypatch):
        monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", 10.0)
        monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 10000)
        assert signals.max_contracts_for_cash(0) == 1
        assert signals.max_contracts_for_cash(-5.0) == 1
        assert signals.max_contracts_for_cash(5.0) == 1
        assert signals.max_contracts_for_cash(10.0) == 1
        assert signals.max_contracts_for_cash(25.0) == 2
        assert signals.max_contracts_for_cash(10000.0) == 1000
        assert signals.max_contracts_for_cash(1e12) == 10000

    def test_fractional_cash_floors(self, monkeypatch):
        monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", 10.0)
        monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 10000)
        assert signals.max_contracts_for_cash(29.99) == 2

    def test_unit_below_one_clamped_to_one(self, monkeypatch):
        monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", 0.5)
        monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 10000)
        # unit = max(1.0, 0.5) = 1.0 -> 2 contracts for $2.50
        assert signals.max_contracts_for_cash(2.5) == 2
        assert signals.max_contracts_for_cash(0.5) == 1

    def test_zero_unit_clamped_to_one(self, monkeypatch):
        monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", 0.0)
        monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 10000)
        assert signals.max_contracts_for_cash(5.0) == 5

    def test_negative_unit_clamped_to_one(self, monkeypatch):
        monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", -5.0)
        monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 10000)
        assert signals.max_contracts_for_cash(3.0) == 3

    def test_cap_zero_floors_to_one(self, monkeypatch):
        monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", 10.0)
        monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 0)
        assert signals.max_contracts_for_cash(100.0) == 1


# ---------------------------------------------------------------------------
# floor_contracts
# ---------------------------------------------------------------------------


class TestFloorContracts:
    def test_none_is_zero(self):
        assert signals.floor_contracts(None) == 0.0

    @pytest.mark.parametrize("n,expected", [
        (1.239, 1.23),
        (1.999, 1.99),
        (0.01, 0.01),
        (0.005, 0.0),
        (0.0, 0.0),
        (1e-9, 0.0),
        (2.0, 2.0),
    ])
    def test_floors_to_cent(self, n, expected):
        assert signals.floor_contracts(n) == expected

    def test_numeric_string_coerced(self):
        assert signals.floor_contracts("1.239") == 1.23

    @pytest.mark.parametrize("n", [0.0, 0.5, 1.0, 1.234, 7.891, 123.456])
    def test_two_decimal_property(self, n):
        out = signals.floor_contracts(n)
        assert isinstance(out, float)
        assert out == pytest.approx(math.floor(n * 100) / 100)
        assert abs(out * 100 - round(out * 100)) < 1e-9

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): floor_contracts(-0.5) returns -0.5, but its docstring "
        "says 'or 0 if below it' (the 0.01 minimum lot), so a negative "
        "sizing input is returned as a negative contract count instead of 0. "
        "If this XPASSes the clamp is added and the assertion becomes the "
        "contract."))
    def test_negative_input_is_zero_not_negative(self):
        assert signals.floor_contracts(-0.5) == 0.0


# ---------------------------------------------------------------------------
# BidHistory
# ---------------------------------------------------------------------------


class TestBidHistoryExtended:
    @pytest.mark.parametrize("bid,expected", [(150, 100), (-5, 0),
                                             (None, 0), (99, 99),
                                             (0, 0)])
    def test_track_clamps_price_to_zero_one_hundred(self, bid, expected):
        bh = _bh()
        bh.track_bid("T", bid, 1000.0)
        assert bh.get_history("T") == [(1000.0, expected)]

    def test_track_returns_per_ticker_history_and_appends(self):
        bh = _bh()
        first = bh.track_bid("T", 50, 1000.0)
        second = bh.track_bid("T", 55, 1001.0)
        assert first is second
        assert second == [(1000.0, 50), (1001.0, 55)]

    def test_stale_entries_evicted_on_track(self):
        bh = _bh()
        bh._bid_hist["T"] = [(1000.0 - 2000.0, 10), (1000.0 - 100.0, 20)]
        bh.track_bid("T", 30, 1000.0)
        assert bh.get_history("T") == [(900.0, 20), (1000.0, 30)]

    def test_per_ticker_cap_keeps_last_1000(self):
        bh = _bh()
        now = 100000.0
        for i in range(1005):
            bh.track_bid("T", 50, now + i)
        hist = bh.get_history("T")
        assert len(hist) == 1000
        assert hist[0] == (now + 5, 50)
        assert hist[-1] == (now + 1004, 50)

    def test_total_ticker_cap_soft_evicts_to_last_120_beyond_200(self):
        """The cap is soft: at 201 tickers it keeps the last 120; the count then
        drifts back up to 200 before the next eviction, so a hard 120 bound is
        not the contract."""
        bh = _bh()
        for i in range(201):
            bh.track_bid(f"T{i:03d}", 50, 1000.0)
        assert len(bh._bid_hist) == 120
        assert "T080" not in bh._bid_hist
        assert "T081" in bh._bid_hist
        assert "T200" in bh._bid_hist
        for i in range(201, 210):
            bh.track_bid(f"T{i:03d}", 50, 1000.0)
        assert len(bh._bid_hist) == 129
        assert "T000" not in bh._bid_hist
        assert "T209" in bh._bid_hist

    def test_get_history_unknown_returns_empty(self):
        assert _bh().get_history("NOPE") == []

    def test_compute_momentum_single_point_zero(self):
        bh = _bh()
        bh._bid_hist["T"] = [(360.0, 70)]
        assert bh.compute_momentum("T", 360.0) == 0.0

    def test_compute_momentum_two_point_slope(self):
        bh = _bh()
        bh._bid_hist["T"] = [(300.0, 50), (360.0, 70)]
        assert bh.compute_momentum("T", 360.0) == pytest.approx(20.0)

    def test_compute_momentum_ols_three_points(self):
        bh = _bh()
        bh._bid_hist["T"] = [(240.0, 50), (300.0, 60), (360.0, 70)]
        assert bh.compute_momentum("T", 360.0) == pytest.approx(10.0)

    def test_compute_momentum_lookback_excludes_older_points(self):
        bh = _bh()
        bh._bid_hist["T"] = [(0.0, 50), (300.0, 55), (360.0, 70)]
        assert bh.compute_momentum("T", 360.0, 1.0) == pytest.approx(15.0)

    def test_compute_momentum_duplicate_timestamps_zero(self):
        bh = _bh()
        bh._bid_hist["T"] = [(300.0, 50), (300.0, 55), (300.0, 60)]
        assert bh.compute_momentum("T", 300.0) == 0.0

    @pytest.mark.parametrize("points,now", [
        ([(300.0, 50), (400.0, 70)], 360.0),   # last in the future
        ([(300.0, 50), (100.0, 70)], 360.0),   # last stale > 1s
    ])
    def test_compute_momentum_future_or_stale_last_zero(self, points, now):
        bh = _bh()
        bh._bid_hist["T"] = points
        assert bh.compute_momentum("T", now) == 0.0

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): compute_momentum returns nan when a non-finite "
        "timestamp or bid sits inside the lookback window (an inf timestamp "
        "passes the t >= cutoff filter), instead of the documented 0.0; nan "
        "is truthy in Python so a corrupt series can be misread as real "
        "momentum. If this XPASSes the non-finite guard is added and the "
        "assertion becomes the contract."))
    @pytest.mark.parametrize("points", [
        [(300.0, 50), (float("inf"), 60), (360.0, 70)],
        [(300.0, 50), (330.0, float("inf")), (360.0, 70)],
        [(300.0, 50), (330.0, float("nan")), (360.0, 70)],
    ])
    def test_non_finite_value_in_window_is_zero_not_nan(self, points):
        bh = _bh()
        bh._bid_hist["T"] = points
        mom = bh.compute_momentum("T", 360.0)
        assert math.isfinite(mom) and mom == 0.0


class TestBidHistoryPersistence:
    def _prep(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "SUPERBOT_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(config, "DRY_RUN", True)
        return tmp_path

    def test_maybe_save_persists_to_disk(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        fake = time.time() + 100000.0
        monkeypatch.setattr(signals.time, "time", lambda: fake)
        bh = _bh(fake - 100.0)
        bh.track_bid("T", 50, fake)
        bh.maybe_save(fake)
        path = _hist_file(bh)
        assert path.exists()
        assert json.loads(path.read_text())["T"] == [[fake, 50]]

    def test_maybe_save_ttl_cleanup_after_50_calls(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        fake = time.time() + 100000.0
        monkeypatch.setattr(signals.time, "time", lambda: fake)
        bh = _bh(fake)
        bh._bid_hist["OLD"] = [(fake - 4000.0, 50)]
        bh._bid_hist["NEW"] = [(fake, 60)]
        # advance the fake clock by 10s per call so the 5s save interval elapses
        # on every call and the 50th call's TTL cleanup is actually written
        for i in range(50):
            bh.maybe_save(fake + i * 10)
        assert "OLD" not in bh._bid_hist
        assert "NEW" in bh._bid_hist
        assert "OLD" not in json.loads(_hist_file(bh).read_text())

    def test_force_save_writes_file(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        bh = _bh()
        bh.track_bid("T", 50, 1000.0)
        bh.force_save()
        assert json.loads(_hist_file(bh).read_text())["T"] == [[1000.0, 50]]

    def test_force_save_swallows_save_errors(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        bh = _bh()

        def boom():
            raise OSError("disk full")

        bh._save = boom
        assert bh.force_save() is None

    def test_load_ttl_respects_ttl_and_force(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        clock = {"now": 2000.0}
        monkeypatch.setattr(signals.time, "time", lambda: clock["now"])
        bh = _bh()
        path = _hist_file(bh)
        path.write_text(json.dumps({"T": [[1000.0, 50]]}))
        bh._load(force=True)
        assert bh.get_history("T") == [(1000.0, 50)]
        path.write_text(json.dumps({"T": [[2000.0, 99]]}))
        clock["now"] = 2030.0  # within the 60s TTL
        bh._load()
        assert bh.get_history("T") == [(1000.0, 50)]  # not reloaded
        bh._load(force=True)
        assert bh.get_history("T") == [(2000.0, 99)]

    def test_load_corrupt_json_starts_empty(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        bh = _bh()
        _hist_file(bh).write_text("not json")
        bh._load(force=True)
        assert bh.get_history("T") == []

    def test_load_missing_file_starts_empty(self, monkeypatch, tmp_path):
        self._prep(monkeypatch, tmp_path)
        bh = _bh()
        bh._load(force=True)
        assert bh.get_history("T") == []


# ---------------------------------------------------------------------------
# record_ws_bbo
# ---------------------------------------------------------------------------


class TestRecordWsBboExtended:
    def test_no_only_records_no_side(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert signals.record_ws_bbo("T", None, no_bid_cents=9,
                                     bid_hist=bh, observed_at=1000.0)
        assert bh.get_history("T") == []
        assert bh.get_history("T:no") == [(1000.0, 9)]

    def test_yes_only_records_yes_side(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert signals.record_ws_bbo("T", 50, bid_hist=bh, observed_at=1000.0)
        assert bh.get_history("T") == [(1000.0, 50)]
        assert bh.get_history("T:no") == []

    @pytest.mark.parametrize("price", [1, 99])
    def test_price_bounds_one_and_ninety_nine_accepted(self, monkeypatch, price):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert signals.record_ws_bbo("T", price, bid_hist=bh,
                                     observed_at=1000.0)
        assert bh.get_history("T") == [(1000.0, price)]

    @pytest.mark.parametrize("price", [0, 100, -1, 101])
    def test_price_out_of_bounds_rejected(self, price):
        bh = _bh(1000.0)
        assert not signals.record_ws_bbo("T", price, bid_hist=bh,
                                        observed_at=1000.0)
        assert bh.get_history("T") == []

    @pytest.mark.parametrize("price", [True, False])
    def test_bool_price_rejected(self, price):
        bh = _bh(1000.0)
        assert not signals.record_ws_bbo("T", price, bid_hist=bh,
                                        observed_at=1000.0)
        assert bh.get_history("T") == []

    def test_one_second_boundary_inclusive(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert signals.record_ws_bbo("T", 50, bid_hist=bh,
                                     observed_at=999.0)
        assert bh.get_history("T") == [(999.0, 50)]

    def test_just_over_one_second_stale_rejected(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert not signals.record_ws_bbo("T", 50, bid_hist=bh,
                                        observed_at=998.9999)
        assert bh.get_history("T") == []

    @pytest.mark.parametrize("bad", ["abc", object(), [], {}])
    def test_non_numeric_observed_at_rejected(self, bad):
        bh = _bh(1000.0)
        assert not signals.record_ws_bbo("T", 50, bid_hist=bh,
                                        observed_at=bad)
        assert bh.get_history("T") == []

    def test_numeric_string_observed_at_coerced(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert signals.record_ws_bbo("T", 50, bid_hist=bh,
                                     observed_at="1000.0")
        assert bh.get_history("T") == [(1000.0, 50)]

    def test_float_price_truncated_to_int(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert signals.record_ws_bbo("T", 91.5, bid_hist=bh,
                                     observed_at=1000.0)
        assert bh.get_history("T") == [(1000.0, 91)]

    def test_both_prices_none_rejected(self, monkeypatch):
        monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
        bh = _bh(1000.0)
        assert not signals.record_ws_bbo("T", None, no_bid_cents=None,
                                        bid_hist=bh, observed_at=1000.0)
        assert bh.get_history("T") == []
        assert bh.get_history("T:no") == []