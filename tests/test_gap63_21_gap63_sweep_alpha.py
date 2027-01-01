#!/usr/bin/env python3
"""Tests for sweep_alpha.py (GAP63-21).

Covers: load_tickers, reset_bid_hist, run_combo. DRY only: pure/mocked
fixtures, no live network/keys/services, no production source edits.
"""

import json
import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import sweep_alpha


# ---------------------------------------------------------------------------
# load_tickers
# ---------------------------------------------------------------------------


class TestLoadTickers:
    def test_load_tickers_returns_sim_build_tickers(self):
        fake_df = MagicMock()
        fake_tickers = ["T1", "T2", "T3"]
        with patch.object(sweep_alpha.sim, "load_days", return_value=fake_df), \
             patch.object(sweep_alpha.sim, "build_tickers", return_value=fake_tickers):
            result = sweep_alpha.load_tickers()
        assert result == fake_tickers

    def test_load_tickers_calls_load_days_with_days(self):
        captured = {}
        def fake_load_days(days):
            captured["days"] = days
            return MagicMock()
        with patch.object(sweep_alpha.sim, "load_days", side_effect=fake_load_days), \
             patch.object(sweep_alpha.sim, "build_tickers", return_value=[]):
            sweep_alpha.load_tickers()
        assert captured["days"] == sweep_alpha.DAYS


# ---------------------------------------------------------------------------
# reset_bid_hist
# ---------------------------------------------------------------------------


class TestResetBidHist:
    def test_reset_bid_hist_creates_fresh_bid_history(self):
        # First set _default_bid_hist to something non-default
        sweep_alpha.sig._default_bid_hist = sweep_alpha.sig.BidHistory()
        sweep_alpha.sig._default_bid_hist._bid_hist["ticker"] = [(100.0, 1)]
        assert len(sweep_alpha.sig._default_bid_hist._bid_hist) > 0

        sweep_alpha.reset_bid_hist()
        assert isinstance(sweep_alpha.sig._default_bid_hist, sweep_alpha.sig.BidHistory)
        assert len(sweep_alpha.sig._default_bid_hist._bid_hist) == 0


# ---------------------------------------------------------------------------
# run_combo
# ---------------------------------------------------------------------------


class TestRunCombo:
    def _make_sim_result(self, trades=None, max_dd=0.05, halted=False):
        s = MagicMock()
        s.trades = trades or []
        s.max_dd = max_dd
        s.rm = MagicMock()
        s.rm.state = MagicMock()
        s.rm.state.halted = halted
        return s

    def test_run_combo_basic_metrics(self):
        trades = [
            {"won": True, "pnl": 10.0},
            {"won": False, "pnl": -5.0},
            {"won": True, "pnl": 8.0},
        ]
        params = {
            "entry_band_min": 75,
            "entry_window_start": 2,
            "entry_window_end": 11,
            "model_prob_min": 0.6,
            "min_ev_edge_pct": 0.02,
            "kelly_fraction": 0.5,
        }
        sim_result = self._make_sim_result(trades=trades, max_dd=0.03, halted=False)

        with patch.object(sweep_alpha.config, "ENTRY_BAND_MIN", 0), \
             patch.object(sweep_alpha.config, "ENTRY_BAND_MAX", 99), \
             patch.object(sweep_alpha.config, "ENTRY_WINDOW_START_MIN", 0.0), \
             patch.object(sweep_alpha.config, "ENTRY_WINDOW_END_MIN", 0.0), \
             patch.object(sweep_alpha.config, "MODEL_PROB_MIN", 0.0), \
             patch.object(sweep_alpha.config, "MIN_EV_EDGE_PCT", 0.0), \
             patch.object(sweep_alpha.config, "KELLY_FRACTION", 0.0), \
             patch.object(sweep_alpha, "reset_bid_hist"), \
             patch.object(sweep_alpha.sim, "simulate", return_value=sim_result):
            result = sweep_alpha.run_combo(params, ["T1", "T2"])

        assert result["trades"] == 3
        assert abs(result["win_rate"] - (2 / 3 * 100)) < 1e-9
        assert abs(result["total_pnl"] - 13.0) < 1e-9
        assert abs(result["avg_pnl_per_trade"] - (13.0 / 3)) < 1e-9
        assert abs(result["max_drawdown"] - 3.0) < 1e-9  # 0.03 * 100
        assert abs(result["profit_factor"] - (18.0 / 5.0)) < 1e-9
        assert result["halted"] is False

    def test_run_combo_no_trades(self):
        params = {
            "entry_band_min": 70,
            "entry_window_start": 2,
            "entry_window_end": 11,
            "model_prob_min": 0.0,
            "min_ev_edge_pct": 0.01,
            "kelly_fraction": 0.25,
        }
        sim_result = self._make_sim_result(trades=[], max_dd=0.0, halted=True)

        with patch.object(sweep_alpha, "reset_bid_hist"), \
             patch.object(sweep_alpha.sim, "simulate", return_value=sim_result):
            result = sweep_alpha.run_combo(params, [])

        assert result["trades"] == 0
        assert result["win_rate"] == 0.0
        assert result["total_pnl"] == 0.0
        assert result["avg_pnl_per_trade"] == 0.0
        assert result["profit_factor"] == 0.0
        assert result["halted"] is True

    def test_run_combo_all_wins_profit_factor_inf(self):
        trades = [{"won": True, "pnl": 5.0}, {"won": True, "pnl": 10.0}]
        sim_result = self._make_sim_result(trades=trades)

        params = {
            "entry_band_min": 80,
            "entry_window_start": 2,
            "entry_window_end": 15,
            "model_prob_min": 0.75,
            "min_ev_edge_pct": 0.05,
            "kelly_fraction": 1.0,
        }
        with patch.object(sweep_alpha, "reset_bid_hist"), \
             patch.object(sweep_alpha.sim, "simulate", return_value=sim_result):
            result = sweep_alpha.run_combo(params, ["T1"])

        assert result["profit_factor"] == float("inf")

    def test_run_combo_all_losses_profit_factor_zero(self):
        trades = [{"won": False, "pnl": -3.0}, {"won": False, "pnl": -2.0}]
        sim_result = self._make_sim_result(trades=trades)

        params = {
            "entry_band_min": 70,
            "entry_window_start": 2,
            "entry_window_end": 11,
            "model_prob_min": 0.0,
            "min_ev_edge_pct": 0.01,
            "kelly_fraction": 0.25,
        }
        with patch.object(sweep_alpha, "reset_bid_hist"), \
             patch.object(sweep_alpha.sim, "simulate", return_value=sim_result):
            result = sweep_alpha.run_combo(params, [])

        assert result["profit_factor"] == 0.0
        assert abs(result["total_pnl"] - (-5.0)) < 1e-9

    def test_run_combo_sets_config_knobs(self):
        """Verify run_combo writes all expected config knobs."""
        params = {
            "entry_band_min": 85,
            "entry_window_start": 2,
            "entry_window_end": 15,
            "model_prob_min": 0.6,
            "min_ev_edge_pct": 0.05,
            "kelly_fraction": 0.5,
        }
        sim_result = self._make_sim_result(trades=[])

        config_mod = sweep_alpha.config
        with patch.object(config_mod, "ENTRY_BAND_MIN", 0), \
             patch.object(config_mod, "ENTRY_BAND_MAX", 99), \
             patch.object(config_mod, "ENTRY_WINDOW_START_MIN", 0.0), \
             patch.object(config_mod, "ENTRY_WINDOW_END_MIN", 0.0), \
             patch.object(config_mod, "MODEL_PROB_MIN", 0.0), \
             patch.object(config_mod, "MIN_EV_EDGE_PCT", 0.0), \
             patch.object(config_mod, "KELLY_FRACTION", 0.0), \
             patch.object(config_mod, "NO_ONLY", False), \
             patch.object(config_mod, "ALLOW_NO_BUYS", False), \
             patch.object(config_mod, "ALLOW_YES_BUYS", True), \
             patch.object(config_mod, "AGGRESSIVE_FILL", False), \
             patch.object(config_mod, "MODEL_TYPE", "none"), \
             patch.object(sweep_alpha, "reset_bid_hist"), \
             patch.object(sweep_alpha.sim, "simulate", return_value=sim_result):
            sweep_alpha.run_combo(params, ["T1"])
            # Check inside the context before patch restores originals
            assert config_mod.ENTRY_BAND_MIN == 85
            assert config_mod.ENTRY_WINDOW_START_MIN == 2.0
            assert config_mod.ENTRY_WINDOW_END_MIN == 15.0
            assert config_mod.MODEL_PROB_MIN == 0.6
            assert config_mod.MIN_EV_EDGE_PCT == 0.05
            assert config_mod.KELLY_FRACTION == 0.5
            assert config_mod.NO_ONLY is True
            assert config_mod.ALLOW_NO_BUYS is True
            assert config_mod.ALLOW_YES_BUYS is False
            assert config_mod.AGGRESSIVE_FILL is True
            assert config_mod.MODEL_TYPE == "gbm"

    def test_run_combo_keys_present(self):
        trades = [{"won": True, "pnl": 1.0}]
        sim_result = self._make_sim_result(trades=trades)
        params = {
            "entry_band_min": 70,
            "entry_window_start": 2,
            "entry_window_end": 11,
            "model_prob_min": 0.0,
            "min_ev_edge_pct": 0.01,
            "kelly_fraction": 0.25,
        }
        with patch.object(sweep_alpha, "reset_bid_hist"), \
             patch.object(sweep_alpha.sim, "simulate", return_value=sim_result):
            result = sweep_alpha.run_combo(params, ["T1"])

        expected_keys = {
            "trades", "win_rate", "total_pnl", "avg_pnl_per_trade",
            "max_drawdown", "profit_factor", "halted",
        }
        assert set(result.keys()) == expected_keys


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


class TestConstants:
    def test_days_non_empty(self):
        assert len(sweep_alpha.DAYS) > 0
        assert all(isinstance(d, str) for d in sweep_alpha.DAYS)

    def test_entry_bands(self):
        assert sweep_alpha.ENTRY_BANDS == [70, 75, 80, 85]

    def test_model_probs(self):
        assert sweep_alpha.MODEL_PROBS == [0, 0.6, 0.75]

    def test_ev_edges(self):
        assert sweep_alpha.EV_EDGES == [0.01, 0.02, 0.05]

    def test_kellys(self):
        assert sweep_alpha.KELLYS == [0.25, 0.5, 1.0]

    def test_windows(self):
        assert sweep_alpha.WINDOWS == [(2, 11), (2, 15)]


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
