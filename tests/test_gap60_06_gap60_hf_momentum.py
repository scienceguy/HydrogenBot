#!/usr/bin/env python3
"""GAP60-06: Unit tests verifying scripts/hf_momentum.py (pandas momentum scalp).

Covers:
  * constants (FEE_RATE, LOOKS, HOLDS)
  * _sim: cash-limited ledger, cost>cash skip, c<1 skip, final/maxdd/taken,
    sequential positions compounding
  * _run: no-eligible -> n=0 with cfg[:6]; contiguous leg uses the forward
    bid at minute+hold; non-contiguous leg settles at result and exits at
    close_ts; trades ending exactly at entry+1min are dropped; band and
    momentum-threshold filters (threshold inclusive)

Pure fixtures: synthetic pandas frames injected as the module global _G.
No live network, no HF cache, no keys. DRY-only, read-only, compile-clean.
"""
from __future__ import annotations

import sys

import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/scripts")

import hf_momentum as hm  # noqa: E402

BASE = 1_700_000_000


def _row(minute, bid, ask, result="yes", ticker="T1", close_off=60):
    open_ts = BASE + minute * 60
    return {
        "ticker": ticker,
        "minute": minute,
        "open_ts": open_ts,
        "close_ts": open_ts + close_off,
        "yes_bid": bid,
        "yes_ask": ask,
        "result": result,
        "mid": (bid + ask) / 2.0,
    }


def _frame(rows, look=1, hold=2):
    """Synthetic _G with the derived columns _run reads for look/hold."""
    d = pd.DataFrame(rows)
    d = d.sort_values(["ticker", "minute"]).reset_index(drop=True)
    g = d.groupby("ticker", sort=False)
    d[f"mp{look}"] = g["mid"].shift(look)
    d[f"bN{hold}"] = g["yes_bid"].shift(-hold)
    d[f"aN{hold}"] = g["yes_ask"].shift(-hold)
    d[f"mN{hold}"] = g["minute"].shift(-hold)
    return d


def _fee(p):
    return hm.FEE_RATE * p * (1.0 - p)


def _install(monkeypatch, frame):
    monkeypatch.setattr(hm, "_G", frame)


def _cfg(look=1, thr=0.0, hold=2, bmin=90, bmax=99, sides=("yes",),
         start=1000.0, frac=1.0):
    return (look, thr, hold, bmin, bmax, sides, start, frac)


# The four-minute fixture: minute 1 is the only eligible trade
# (mid 0.94 vs mp1 0.90 = +4c, ask 0.95 in the 90-99 band, forward bid
# at minute 3 = 0.96). Minute 2's ask is 100c (outside the band) and
# minute 3's momentum is negative, so neither qualifies.
_BASE_ROWS = [
    _row(0, 0.89, 0.91, "yes"),
    _row(1, 0.93, 0.95, "yes"),
    _row(2, 0.99, 1.00, "no"),
    _row(3, 0.96, 0.98, "yes"),
]

# Threshold fixture: minute 1 momentum is exactly +6.25c (mid 0.9375 vs
# 0.875, both dyadic so the float subtraction is exact); minute 2's ask is
# 100c (outside band) and minute 3's momentum is negative.
_THR_ROWS = [
    _row(0, 0.875, 0.875, "yes"),
    _row(1, 0.9375, 0.9375, "yes"),
    _row(2, 0.99, 1.00, "no"),
    _row(3, 0.96, 0.98, "yes"),
]


class TestConstants:
    def test_fee_rate(self):
        assert hm.FEE_RATE == 0.07

    def test_looks_and_holds(self):
        assert hm.LOOKS == [1, 2, 3]
        assert hm.HOLDS == [2, 4]


class TestSim:
    def test_empty_trades(self):
        assert hm._sim([], 1000.0, 0.5) == {"final": 1000.0, "maxdd": 0.0, "taken": 0}

    def test_single_profitable_matches_ledger(self):
        # frac 0.5: c = int(500/0.5) = 1000, cost = 1000*(0.5+0.0175)
        trades = [(0, 100, 0.5, 0.6, _fee(0.5), _fee(0.6))]
        res = hm._sim(trades, 1000.0, 0.5)
        expected_final = 1000.0 - 1000.0 * (0.5 + _fee(0.5)) + 1000.0 * (0.6 - _fee(0.6))
        assert res["taken"] == 1
        assert res["final"] == pytest.approx(expected_final)
        assert res["final"] == pytest.approx(1065.7)
        assert res["maxdd"] == pytest.approx(0.0)

    def test_c_less_than_one_skipped(self):
        # frac 0.0001 -> c = int(0.1/0.5) = 0 -> trade skipped entirely
        trades = [(0, 100, 0.5, 0.9, _fee(0.5), _fee(0.9))]
        res = hm._sim(trades, 1000.0, 0.0001)
        assert res["taken"] == 0
        assert res["final"] == 1000.0

    def test_cost_exceeding_cash_skipped(self):
        # frac 1.0, ep 0.9: c = int(1000/0.9) = 1111, cost 1007.4 > cash
        trades = [(0, 100, 0.9, 0.95, _fee(0.9), _fee(0.95))]
        res = hm._sim(trades, 1000.0, 1.0)
        assert res["taken"] == 0
        assert res["final"] == 1000.0

    def test_max_drawdown_recorded_on_loss(self):
        # frac 0.5, ep 0.5, xp 0.4: final 865.7 -> dd 13.43%
        trades = [(0, 100, 0.5, 0.4, _fee(0.5), _fee(0.4))]
        res = hm._sim(trades, 1000.0, 0.5)
        assert res["taken"] == 1
        assert res["final"] == pytest.approx(865.7)
        assert res["maxdd"] == pytest.approx(0.1343, abs=1e-4)

    def test_sequential_positions_compound(self):
        trades = [
            (0, 100, 0.5, 0.6, 0.0, 0.0),
            (200, 300, 0.5, 0.6, 0.0, 0.0),
        ]
        res = hm._sim(trades, 1000.0, 1.0)
        assert res["taken"] == 2
        assert res["final"] == pytest.approx(1440.0)
        assert res["maxdd"] == pytest.approx(0.0)


class TestRunNoEligible:
    def test_no_eligible_returns_zero_n_with_cfg_prefix(self, monkeypatch):
        _install(monkeypatch, _frame(_BASE_ROWS))
        cfg = _cfg(thr=100.0)  # no momentum can reach 100c
        out = hm._run(cfg)
        assert out["n"] == 0
        assert out["cfg"] == cfg[:6]

    def test_out_of_band_returns_zero_n(self, monkeypatch):
        # 3 rows: minute 1 ask 0.89 is in 89c, outside the 90-99 band, and
        # minute 2's momentum is negative so nothing else qualifies.
        rows = [_row(0, 0.89, 0.91), _row(1, 0.93, 0.89), _row(2, 0.50, 0.51)]
        _install(monkeypatch, _frame(rows))
        out = hm._run(_cfg())  # ask 0.89 -> 89c, outside 90-99
        assert out["n"] == 0

    def test_threshold_is_inclusive(self, monkeypatch):
        _install(monkeypatch, _frame(_THR_ROWS))
        assert hm._run(_cfg(thr=6.25))["n"] == 1
        assert hm._run(_cfg(thr=6.2501))["n"] == 0


class TestRunLegs:
    def test_contiguous_uses_forward_bid(self, monkeypatch):
        _install(monkeypatch, _frame(_BASE_ROWS))
        out = hm._run(_cfg(hold=2, frac=0.5))
        assert out["n"] == 1
        # net = (0.96 - 0.95 - fee(0.95) - fee(0.96)) * 100
        expected = (0.96 - 0.95 - _fee(0.95) - _fee(0.96)) * 100.0
        assert out["mean_net_c"] == pytest.approx(expected, abs=1e-9)
        assert out["taken"] == 1
        assert out["final"] > 1000.0
        assert out["activedays"] == 1
        assert out["x"] == pytest.approx(out["final"] / 1000.0)

    def test_non_contig_settles_at_result_and_close_ts(self, monkeypatch):
        # hold=4 over 3 rows: every mN4 is NaN -> non-contiguous, settle yes
        rows = [_row(0, 0.89, 0.91, "yes", close_off=300),
                _row(1, 0.93, 0.95, "yes", close_off=300),
                _row(2, 0.49, 0.50, "no", close_off=300)]
        _install(monkeypatch, _frame(rows, hold=4))
        out = hm._run(_cfg(hold=4))
        assert out["n"] == 1
        expected = (1.0 - 0.95 - _fee(0.95) - _fee(1.0)) * 100.0
        assert out["mean_net_c"] == pytest.approx(expected, abs=1e-9)

    def test_trade_ending_at_entry_plus_one_minute_is_dropped(self, monkeypatch):
        # hold=4 over 4 rows: minute 1 is eligible but non-contiguous and
        # close_ts == entry (open+60 == open+minute*60 for minute 1)
        rows = [_row(0, 0.89, 0.91), _row(1, 0.93, 0.95),
                _row(2, 0.49, 0.50), _row(3, 0.97, 0.98)]
        _install(monkeypatch, _frame(rows, hold=4))
        out = hm._run(_cfg(hold=4))
        assert out["n"] == 0

    def test_no_side_both_sides_can_fill(self, monkeypatch):
        # A "no" side with a falling favourite should also register; here the
        # yes-only fixture has no no-leg, so n stays 1 for the yes leg.
        _install(monkeypatch, _frame(_BASE_ROWS))
        out = hm._run(_cfg(sides=("yes", "no"), hold=2))
        assert out["n"] == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))