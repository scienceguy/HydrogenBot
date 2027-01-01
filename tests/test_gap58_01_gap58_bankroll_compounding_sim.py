"""Tests for scripts/bankroll_compounding_sim.py (GAP58-01).

Verifies bankroll compounding simulation math boundaries, empty input,
pure/mocked fixtures.
Target scope: scripts/bankroll_compounding_sim.py.

Pure fixtures, no live network/keys/services.
"""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bankroll_compounding_sim as bcs


# ---------------------------------------------------------------------------
# fee_per_contract tests
# ---------------------------------------------------------------------------

class TestFeePerContract:
    def test_fee_at_50c(self):
        # theta=0.095, q=0.50 => 0.095 * 0.5 * 0.5 = 0.02375
        fee = bcs.fee_per_contract(0.50)
        assert abs(fee - 0.02375) < 1e-12

    def test_fee_at_92c(self):
        fee = bcs.fee_per_contract(0.92)
        assert abs(fee - 0.095 * 0.92 * 0.08) < 1e-12

    def test_fee_at_99c(self):
        fee = bcs.fee_per_contract(0.99)
        assert abs(fee - 0.095 * 0.99 * 0.01) < 1e-12

    def test_fee_is_positive_for_valid_price(self):
        assert bcs.fee_per_contract(0.70) > 0
        assert bcs.fee_per_contract(0.90) > 0


# ---------------------------------------------------------------------------
# breakeven_win_rate tests
# ---------------------------------------------------------------------------

class TestBreakevenWinRate:
    def test_breakeven_exceeds_ask_after_fee(self):
        ask = 0.90
        entry = ask + bcs.SLIPPAGE_DOLLARS  # 0.91
        fee = bcs.fee_per_contract(entry)
        be = bcs.breakeven_win_rate(ask)
        assert abs(be - (entry + fee)) < 1e-12
        assert be > ask

    def test_breakeven_for_92c_band(self):
        be = bcs.breakeven_win_rate(0.92)
        assert be > 0.92
        assert be < 1.0


# ---------------------------------------------------------------------------
# band_lo tests
# ---------------------------------------------------------------------------

class TestBandLo:
    def test_price_in_92_95_band(self):
        assert bcs.band_lo(0.93) == 0.92
        assert bcs.band_lo(0.92) == 0.92
        assert bcs.band_lo(0.949999) == 0.92

    def test_price_in_95_97_band(self):
        assert bcs.band_lo(0.95) == 0.95
        assert bcs.band_lo(0.96) == 0.95

    def test_price_in_97_99_band(self):
        assert bcs.band_lo(0.97) == 0.97
        assert bcs.band_lo(0.98) == 0.97

    def test_price_above_all_bands_returns_last_lo(self):
        assert bcs.band_lo(0.995) == 0.97


# ---------------------------------------------------------------------------
# wilson_lower_bound tests
# ---------------------------------------------------------------------------

class TestWilsonLowerBound:
    def test_zero_n_returns_zero(self):
        assert bcs.wilson_lower_bound(0, 0) == 0.0
        assert bcs.wilson_lower_bound(5, 0) == 0.0

    def test_all_wins_lcb(self):
        lcb = bcs.wilson_lower_bound(100, 100)
        assert 0.0 < lcb < 1.0

    def test_all_losses_lcb(self):
        lcb = bcs.wilson_lower_bound(0, 100)
        assert lcb >= 0.0

    def test_lcb_decreases_as_n_decreases(self):
        lcb_large = bcs.wilson_lower_bound(95, 100)
        lcb_small = bcs.wilson_lower_bound(19, 20)
        # same p_hat but smaller n -> wider margin -> lower LCB
        assert lcb_small <= lcb_large + 1e-12


# ---------------------------------------------------------------------------
# ledger_observations tests
# ---------------------------------------------------------------------------

class TestLedgerObservations:
    def test_empty_paths_returns_all_zero(self):
        obs = bcs.ledger_observations([])
        for lo, _ in bcs.BANDS:
            assert obs[lo] == [0, 0]

    def test_nonexistent_file_returns_all_zero(self):
        obs = bcs.ledger_observations(["/nonexistent/file.jsonl"])
        for lo, _ in bcs.BANDS:
            assert obs[lo] == [0, 0]

    def test_calibration_ledger_counts_wins(self, tmp_path):
        p = tmp_path / "cal.jsonl"
        rows = [
            {"outcome": 1.0, "side": "YES", "entry_price": 0.93},
            {"outcome": 0.0, "side": "YES", "entry_price": 0.93},
            {"outcome": 0.0, "side": "NO", "entry_price": 0.93},  # NO wins when outcome < 0.5
            {"outcome": None, "side": "YES", "entry_price": 0.93},  # skipped
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        obs = bcs.ledger_observations([str(p)])
        lo = bcs.band_lo(0.93)  # 0.92
        assert obs[lo][0] == 2  # YES win, NO win
        assert obs[lo][1] == 3  # null outcome skipped

    def test_paper_ledger_settlement_counts(self, tmp_path):
        p = tmp_path / "paper.jsonl"
        rows = [
            {"event": "settlement", "pnl": 1.50, "entry_price": 0.95},
            {"event": "settlement", "pnl": -0.50, "entry_price": 0.95},
            {"event": "settlement", "pnl": 0.00, "entry_price": 0.95},  # not a win
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        obs = bcs.ledger_observations([str(p)])
        lo = bcs.band_lo(0.95)  # 0.95
        assert obs[lo][0] == 1  # only pnl > 0
        assert obs[lo][1] == 3

    def test_malformed_line_skipped(self, tmp_path):
        p = tmp_path / "bad.jsonl"
        p.write_text("{not json}\n" + json.dumps({"entry_price": 0.93, "outcome": 1.0, "side": "YES"}) + "\n")
        obs = bcs.ledger_observations([str(p)])
        lo = bcs.band_lo(0.93)
        assert obs[lo] == [1, 1]


# ---------------------------------------------------------------------------
# planning_win_rates tests
# ---------------------------------------------------------------------------

class TestPlanningWinRates:
    def test_empty_obs_uses_defaults(self):
        rates = bcs.planning_win_rates({})
        for lo, _ in bcs.BANDS:
            assert rates[lo] == bcs.DEFAULT_WIN_RATES[lo]

    def test_none_obs_uses_defaults(self):
        rates = bcs.planning_win_rates(None)
        for lo, _ in bcs.BANDS:
            assert rates[lo] == bcs.DEFAULT_WIN_RATES[lo]

    def test_high_n_uses_wilson_lcb(self):
        obs = {0.92: [95, 100]}
        rates = bcs.planning_win_rates(obs)
        p, n = rates[0.92]
        assert n == 100
        assert p < 0.95  # LCB below raw p_hat
        assert p > 0.0

    def test_low_n_uses_default(self):
        obs = {0.92: [95, 29]}  # n < MIN_OBS_LCB
        rates = bcs.planning_win_rates(obs)
        assert rates[0.92] == bcs.DEFAULT_WIN_RATES[0.92]


# ---------------------------------------------------------------------------
# kelly_fraction tests
# ---------------------------------------------------------------------------

class TestKellyFraction:
    def test_kelly_at_break_even_is_zero(self):
        p = 0.50
        q = 0.50
        f = bcs.kelly_fraction(p, q)
        assert abs(f - 0.0) < 1e-12

    def test_kelly_positive_with_edge(self):
        f = bcs.kelly_fraction(0.60, 0.50)
        assert f > 0

    def test_kelly_capped_at_0_and_1(self):
        f = bcs.kelly_fraction(0.99, 0.01)
        assert f <= 1.0
        f = bcs.kelly_fraction(0.01, 0.99)
        assert f >= 0.0


# ---------------------------------------------------------------------------
# hours tests
# ---------------------------------------------------------------------------

class TestHours:
    def test_hours_positive(self):
        h = bcs.hours(100, 5)
        assert h > 0
        assert h == 100 / (5 * 4.0)

    def test_hours_zero_trades(self):
        h = bcs.hours(0, 5)
        assert h == 0.0

    def test_hours_infinite_when_no_rungs(self):
        h = bcs.hours(100, 0)
        assert h == float("inf")


# ---------------------------------------------------------------------------
# run_one tests (mocked RNG)
# ---------------------------------------------------------------------------

class TestRunOne:
    def test_run_one_returns_runresult(self):
        rng = np.random.default_rng(42)
        win_rates = {0.92: (0.94, 0), 0.95: (0.97, 0), 0.97: (0.985, 0)}
        res = bcs.run_one(rng, 0.03, start=35.0, win_rates=win_rates,
                          shock_prob=0.0, concurrent=1, max_trades=10,
                          liquidity=100)
        assert isinstance(res, bcs.RunResult)
        assert res.trades >= 0
        assert isinstance(res.ruined, bool)
        assert isinstance(res.stuck, bool)
        assert res.final_balance >= 0
        assert res.max_drawdown >= 0
        assert set(res.hits.keys()) == set(bcs.MILESTONES)

    def test_run_one_stuck_when_balance_too_low(self):
        rng = np.random.default_rng(42)
        win_rates = {0.92: (0.94, 0), 0.95: (0.97, 0), 0.97: (0.985, 0)}
        res = bcs.run_one(rng, 0.03, start=0.01, win_rates=win_rates,
                          shock_prob=0.0, concurrent=1, max_trades=100,
                          liquidity=100)
        assert res.stuck
        assert res.trades == 0

    def test_run_one_respects_max_trades(self):
        rng = np.random.default_rng(42)
        win_rates = {0.92: (0.94, 0), 0.95: (0.97, 0), 0.97: (0.985, 0)}
        res = bcs.run_one(rng, 0.03, start=35.0, win_rates=win_rates,
                          shock_prob=0.0, concurrent=1, max_trades=1,
                          liquidity=100)
        assert res.trades <= 1


# ---------------------------------------------------------------------------
# representative_path tests
# ---------------------------------------------------------------------------

class TestRepresentativePath:
    def test_representative_path_returns_tuple(self):
        rows, t, bal, dd = bcs.representative_path(0.03, n_show=5, seed=1)
        assert isinstance(rows, list)
        assert isinstance(t, int)
        assert isinstance(bal, float)
        assert isinstance(dd, float)
        for row in rows:
            assert len(row) == 7  # t, q, contracts, W/L, pnl, bal, dd


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
