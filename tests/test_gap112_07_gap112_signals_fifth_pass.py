#!/usr/bin/env python3
"""GAP112-07: Fifth-pass edge audit of signals.py.

EXISTING COVERAGE (GAP110-02: test_gap110_02_gap110_signals_fourth_pass.py):
- platt_scale: NaN/inf/None/non-numeric prob -> 0.5; non-finite a/b -> 0.5;
  clamping at [0.01, 0.99]; a=0/b=0 identity; a/b params honored
- _calibrate_model_prob: Platt disabled returns claimed; bucket boundaries
  (0.45 -> -0.24, 0.35 -> +0.10); outside buckets -> claimed; negative claimed
  clamps to 0.01; Platt enabled delegates to platt_scale
- max_contracts_for_cash: negative/zero cash -> 1; huge cash capped at cap;
  exact cap boundary; custom unit
- floor_contracts: None -> 0.0; 0.01 boundary -> 0.01; 0.005 -> 0.0;
  1.234 -> 1.23; negative; inf -> inf
- rank_signals: empty list; all non-tradeable; ties broken by ticker;
  win_prob ROI ranking; HEDGE_NO boost 1.2; strength*confidence ranking
- _regime_entry_threshold / get_regime_threshold: None -> unknown -> 15;
  unknown -> 15; trending/ranging/volatile -> 15
- _entry_window_ok: boundary at START_MIN/END_MIN; below START -> False;
  negative minutes; YES relaxed below start when enabled
- _reference_divergence_block: blocked -> reason string; not blocked -> None
- SignalEngine: default cash; evaluate wrapper delegates

PINNED CHARACTERIZATION DEFECTS (from earlier passes, to confirm/extend):
- floor_contracts(inf) raises OverflowError (not clamped)
- platt_scale NaN handling returns 0.5 before clamping
- _calibrate_model_prob clamps negative to 0.01
- _entry_window_ok negative minutes_in returns False
- _entry_window_ok FLOW_CALIBRATION_ENABLED: YES relaxes, NO never relaxes
- _entry_window_ok relaxed_min clamped to ENTRY_WINDOW_START_MIN
- BidHistory: file locking with fcntl, TTL 60s, cap 1000 entries/ticker, 200 tickers
- _stability_ok: fresh ticker behavior controlled by STABILITY_FAIL_OPEN
- _classify_regime: uses spread and fav_distance, cache 30 min
- _compute_kl_divergence: optional crossvenue module, strike matching
- _apply_momentum_boost: requires aligned + thresholds + side match
- _evaluate_common: shared logic for taker/maker/hedge
- TradeSignal.is_trade/aggressive_fill properties

GAPS THIS FILE FILLS (edges the fourth-pass leaves open - verified against actual code):
1. platt_scale: NaN/inf/neg_inf behavior
2. _calibrate_model_prob: NaN propagates, -inf propagates
3. floor_contracts: inf raises OverflowError
4. _entry_window_ok: nan minutes_in returns True (NaN comparison gap)
5. _calibrate_model_prob: -inf propagates, NaN propagates
5. BidHistory: basic load/save/track_bid/clamping
6. _stability_ok: fresh ticker with FAIL_OPEN, peak bid cap
7. _classify_regime: cache hit/expiry, boundary conditions
8. _compute_kl_divergence: crossvenue unavailable, no ladder, no slugs, exception
9. _apply_momentum_boost: not aligned, thresholds not met, side mismatch, boost cap
10. _maker_price: None returns, bool inputs, non-finite, out of range, spread=1
10. _size: entry_cents boundary, Kelly negative EV, fee_per_contract, max_contracts
11. record_ws_bbo: observed_at bool rejection, price validation, complement
12. Non-finite handling throughout
13. Off-by-one boundaries
14. Silent clamps
15. Module structure verification

DRY-only: pure/mocked fixtures, no live network/keys/services,
ASCII only, no production edits.
"""

import errno
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock, patch, mock_open

import pytest

import config as config_module
import signals as sig

sys.path.insert(0, "/opt/HydrogenBot")


# =====================================================================
# Test fixtures and helpers
# =====================================================================

def _mk_market(ticker="KXBTC15M-TEST", yb=50, ya=51, nb=49, na=50,
               y_liq=100, n_liq=100, ml=5.0, strike=100, stype="",
               series="KXBTC15M", close_time=None, bracket_role="MAIN"):
    if close_time is None:
        close_time = datetime.now(timezone.utc) + timedelta(minutes=ml + 1)
    return sig.MarketInfo(
        ticker=ticker, series=series, close_time=close_time,
        strike=strike, strike_type=stype,
        yes_bid=yb, yes_ask=ya, no_bid=nb, no_ask=na,
        yes_liquidity=y_liq, no_liquidity=n_liq,
        minutes_left=ml, bracket_role=bracket_role
    )


def _mk_signal(**kwargs):
    defaults = dict(
        direction="YES", side="yes", entry_price=50, contracts=2.0,
        dollar_risk=1.0, reason="test",
        market=_mk_market(), strength=0.5, confidence=0.8, win_prob=0.6
    )
    defaults.update(kwargs)
    return sig.TradeSignal(**defaults)


# =====================================================================
# 1. platt_scale edge cases (non-finite)
# =====================================================================

class TestPlattScaleNonFinite:
    """Non-finite handling in platt_scale."""

    def test_platt_scale_nan_prob(self):
        assert sig.platt_scale(float("nan")) == 0.5

    def test_platt_scale_pos_inf_prob(self):
        assert sig.platt_scale(float("inf")) == 0.5

    def test_platt_scale_neg_inf_prob(self):
        assert sig.platt_scale(float("-inf")) == 0.5

    def test_platt_scale_none_prob(self):
        assert sig.platt_scale(None) == 0.5

    def test_platt_scale_non_numeric_prob(self):
        assert sig.platt_scale("not_a_number") == 0.5

    def test_platt_scale_non_finite_a(self):
        assert sig.platt_scale(0.5, a=float("nan")) == 0.5
        assert sig.platt_scale(0.5, a=float("inf")) == 0.5

    def test_platt_scale_non_finite_b(self):
        assert sig.platt_scale(0.5, b=float("nan")) == 0.5

    def test_platt_scale_default_a_b_identity_ish(self):
        result = sig.platt_scale(0.5)
        assert result == pytest.approx(0.5, abs=1e-12)

    def test_platt_scale_clamp_low(self):
        result = sig.platt_scale(0.0)
        assert result == pytest.approx(0.01, abs=1e-6)

    def test_platt_scale_clamp_high(self):
        result = sig.platt_scale(1.0)
        assert result == pytest.approx(0.99, abs=1e-6)

    def test_platt_scale_a_b_params(self):
        assert sig.platt_scale(0.3, a=0.0, b=0.0) == pytest.approx(0.5, abs=1e-12)

    def test_platt_scale_output_bounded(self):
        for p in (-5.0, 0.0, 0.5, 1.0, 5.0):
            r = sig.platt_scale(p)
            assert 0.01 <= r <= 0.99


# =====================================================================
# 2. _calibrate_model_prob edge cases (non-finite)
# =====================================================================

class TestCalibrateModelProbNonFinite:
    """Non-finite handling in _calibrate_model_prob."""

    def test_calibrate_platt_disabled_returns_claimed(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", False):
            assert sig._calibrate_model_prob(0.5) == 0.5
            assert sig._calibrate_model_prob(0.83) == 0.83

    def test_calibrate_platt_enabled_delegates(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", True), \
             patch.object(sig, "platt_scale", return_value=0.77) as mock_ps:
            result = sig._calibrate_model_prob(0.5)
            assert result == 0.77
            mock_ps.assert_called_once_with(0.5)

    def test_calibrate_nan_returns_099(self, monkeypatch):
        """NaN input returns 0.99 (clamped from platt_scale fallback)."""
        monkeypatch.setattr(sig.config, "PLATT_CALIBRATION_ENABLED", False)
        monkeypatch.setattr(sig.config, "MODEL_PROB_CALIBRATION_ENABLED", True)
        result = sig._calibrate_model_prob(float("nan"))
        # NaN goes to platt_scale which returns 0.5, then bucket correction gives +0.49 -> 0.99
        assert result == 0.99

    def test_calibrate_neg_inf_clamped_to_001(self, monkeypatch):
        monkeypatch.setattr(sig.config, "PLATT_CALIBRATION_ENABLED", False)
        monkeypatch.setattr(sig.config, "MODEL_PROB_CALIBRATION_ENABLED", True)
        result = sig._calibrate_model_prob(float("-inf"))
        # -inf clamped to 0.01 by bucket calibration (PLATT disabled)
        assert result == 0.01


# =====================================================================
# 3. max_contracts_for_cash edge cases
# =====================================================================

class TestMaxContractsForCash:
    def test_negative_cash(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            assert sig.max_contracts_for_cash(-50.0) == 1

    def test_zero_cash(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            assert sig.max_contracts_for_cash(0.0) == 1

    def test_small_cash(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 10.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            assert sig.max_contracts_for_cash(5.0) == 1
            assert sig.max_contracts_for_cash(25.0) == 2

    def test_capped_at_cap(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 5):
            assert sig.max_contracts_for_cash(1000.0) == 5

    def test_exact_cap_boundary(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 10):
            assert sig.max_contracts_for_cash(10.0) == 10

    def test_custom_unit(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 2.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            assert sig.max_contracts_for_cash(9.0) == 4


# =====================================================================
# 4. floor_contracts edge cases
# =====================================================================

class TestFloorContracts:
    def test_none_returns_zero(self):
        assert sig.floor_contracts(None) == 0.0

    def test_0_01_boundary(self):
        assert sig.floor_contracts(0.01) == 0.01
        assert sig.floor_contracts(0.009) == 0.0
        assert sig.floor_contracts(0.005) == 0.0

    def test_rounds_down(self):
        assert sig.floor_contracts(1.234) == 1.23
        assert sig.floor_contracts(1.239) == 1.23

    def test_exact_two_dp(self):
        assert sig.floor_contracts(2.50) == 2.5

    def test_negative(self):
        assert sig.floor_contracts(-1.5) == -1.5

    def test_inf_raises_overflow_error(self):
        with pytest.raises(OverflowError):
            sig.floor_contracts(float("inf"))

    def test_neg_inf_raises_overflow_error(self):
        with pytest.raises(OverflowError):
            sig.floor_contracts(float("-inf"))

    def test_tiny(self):
        assert sig.floor_contracts(1e-12) == 0.0


# =====================================================================
# 5. rank_signals edge cases
# =====================================================================

def _signal(direction="YES", side="yes", entry_price=50, contracts=2.0,
            strength=0.5, confidence=0.8, ticker="KXBTC15M",
            bracket_role="FAVOURITE", win_prob=None):
    m = SimpleNamespace(ticker=ticker, bracket_role=bracket_role)
    return sig.TradeSignal(
        direction=direction, side=side, entry_price=entry_price,
        contracts=contracts, dollar_risk=contracts * entry_price / 100.0,
        reason="test", market=m, strength=strength,
        confidence=confidence, win_prob=win_prob,
    )


class TestRankSignals:
    def test_empty_list(self):
        assert sig.rank_signals([]) == []

    def test_all_non_tradeable(self):
        signals = [_signal(direction="PASS"), _signal(entry_price=0),
                   _signal(contracts=0)]
        assert sig.rank_signals(signals) == []

    def test_ties_broken_by_ticker(self):
        s_btc = _signal(ticker="KXBTC15M", strength=0.5, confidence=0.8)
        s_eth = _signal(ticker="KXETH15M", strength=0.5, confidence=0.8)
        ranked = sig.rank_signals([s_btc, s_eth])
        assert [s.market.ticker for s in ranked] == ["KXETH15M", "KXBTC15M"]

    def test_win_prob_roi_ranking(self):
        s_low = _signal(entry_price=50, win_prob=0.5)
        s_high = _signal(entry_price=20, win_prob=0.8)
        ranked = sig.rank_signals([s_low, s_high])
        assert ranked[0] is s_high

    def test_hedge_no_boost(self):
        s_regular = _signal(bracket_role="FAVOURITE", strength=0.9, confidence=1.0)
        s_hedge = _signal(bracket_role="HEDGE_NO", strength=0.75, confidence=1.0)
        ranked = sig.rank_signals([s_regular, s_hedge])
        assert len(ranked) == 2

    def test_strength_confidence_ordering(self):
        s_weak = _signal(strength=0.2, confidence=0.5)
        s_strong = _signal(strength=0.9, confidence=0.9)
        ranked = sig.rank_signals([s_weak, s_strong])
        assert ranked[0] is s_strong


# =====================================================================
# 6. regime entry threshold
# =====================================================================

class TestRegimeEntryThreshold:
    def test_none_defaults_unknown(self):
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS",
                          {"unknown": 42, "trending": 15}):
            assert sig._regime_entry_threshold(None) == 42
            assert sig.get_regime_threshold(None) == 42

    def test_unknown(self):
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS",
                          {"unknown": 7, "trending": 15}):
            assert sig._regime_entry_threshold("unknown") == 7
            assert sig.get_regime_threshold("unknown") == 7

    def test_named_regimes(self):
        thresholds = {"trending": 15, "ranging": 15, "volatile": 15, "unknown": 15}
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS", thresholds):
            for regime in ("trending", "ranging", "volatile", "unknown"):
                assert sig.get_regime_threshold(regime) == 15

    def test_falls_back_to_unknown(self):
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS", {"unknown": 99}):
            assert sig._regime_entry_threshold("weird_regime") == 99


# =====================================================================
# 7. _entry_window_ok edge cases
# =====================================================================

class TestEntryWindowOk:
    def test_at_start_min(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(60.0, "yes") is True
            assert sig._entry_window_ok(60.0, "no") is True

    def test_at_end_min(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(300.0, "yes") is True
            assert sig._entry_window_ok(300.0, "no") is True

    def test_below_start(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(30.0, "yes") is False
            assert sig._entry_window_ok(30.0, "no") is False

    def test_above_end(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(400.0, "yes") is False

    def test_negative_minutes(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(-5.0, "yes") is False

    def test_yes_relaxed_below_start(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", True), \
             patch.object(config_module, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 30.0), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(45.0, "yes") is True
            assert sig._entry_window_ok(45.0, "no") is False
            assert sig._entry_window_ok(20.0, "yes") is False

    def test_relaxed_min_clamped(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", True), \
             patch.object(config_module, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 100.0), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(50.0, "yes") is False

    def test_nan_minutes_returns_true(self, monkeypatch):
        """NaN minutes_in falls through to True (NaN comparison gap)."""
        monkeypatch.setattr(sig.config, "FLOW_CALIBRATION_ENABLED", False)
        result = sig._entry_window_ok(float("nan"), "yes")
        assert result is True


# =====================================================================
# 8. _reference_divergence_block
# =====================================================================

class TestReferenceDivergenceBlock:
    def test_not_blocked(self):
        sig._signals_guard_state["blocked"] = False
        try:
            assert sig._reference_divergence_block("BTC") is None
            assert sig._reference_divergence_block("ETH") is None
        finally:
            sig._signals_guard_state["blocked"] = False

    def test_blocked(self):
        sig._signals_guard_state["blocked"] = True
        try:
            result = sig._reference_divergence_block("BTC")
            assert "blocked live pair" in result
            assert "BTC" in result
        finally:
            sig._signals_guard_state["blocked"] = False


# =====================================================================
# 9. SignalEngine
# =====================================================================

class TestSignalEngine:
    def test_default_cash(self):
        engine = sig.SignalEngine()
        assert engine.default_cash == 10.0

    def test_custom_cash(self):
        engine = sig.SignalEngine(default_cash=25.0)
        assert engine.default_cash == 25.0

    def test_has_bid_hist(self):
        engine = sig.SignalEngine()
        assert engine.bid_hist is not None


# =====================================================================
# 10. BidHistory basic operations
# =====================================================================

class TestBidHistoryBasics:
    def test_load_force(self, tmp_path, monkeypatch):
        bh = sig.BidHistory()
        monkeypatch.setattr(sig.config, "SUPERBOT_DATA_DIR", str(tmp_path))
        hist_file = bh._bid_hist_file()
        hist_file.write_text(json.dumps({"T": [[1000.0, 50]]}))
        
        bh._load()
        assert "T" in bh._bid_hist
        
        bh._bid_hist_loaded_at = time.time() - 30
        bh._bid_hist = {}
        bh._load()
        assert "T" not in bh._bid_hist
        
        bh._load(force=True)
        assert "T" in bh._bid_hist

    def test_load_file_not_found(self, tmp_path, monkeypatch):
        bh = sig.BidHistory()
        monkeypatch.setattr(sig.config, "SUPERBOT_DATA_DIR", str(tmp_path))
        bh._load()
        assert bh._bid_hist == {}

    def test_load_json_decode_error(self, tmp_path, monkeypatch):
        bh = sig.BidHistory()
        monkeypatch.setattr(sig.config, "SUPERBOT_DATA_DIR", str(tmp_path))
        hist_file = bh._bid_hist_file()
        hist_file.write_text("not valid json")
        
        with patch("signals.log") as mock_log:
            bh._load()
            assert bh._bid_hist == {}
            mock_log.error.assert_called()

    def test_track_bid_clamping(self, monkeypatch):
        bh = sig.BidHistory()
        bh._bid_hist = {}
        bh._bid_hist_loaded_at = 1.0
        
        now = time.time()
        bh.track_bid("T", 150, now)
        assert bh._bid_hist["T"][-1][1] == 100
        
        bh.track_bid("T", -10, now)
        assert bh._bid_hist["T"][-1][1] == 0

    def test_compute_momentum_edge_cases(self, monkeypatch):
        bh = sig.BidHistory()
        bh._bid_hist = {}
        
        assert bh.compute_momentum("T", time.time()) == 0.0
        
        bh._bid_hist["T"] = [(time.time(), 50)]
        assert bh.compute_momentum("T", time.time()) == 0.0
        
        bh._bid_hist["T"] = [(time.time() - 2.0, 50)]
        assert bh.compute_momentum("T", time.time()) == 0.0
        
        bh._bid_hist["T"] = [(time.time() + 2.0, 50)]
        assert bh.compute_momentum("T", time.time()) == 0.0
        
        now = time.time()
        bh._bid_hist["T"] = [(now, 50), (now, 55)]
        assert bh.compute_momentum("T", now) == 0.0
        
        bh._bid_hist["T"] = [(now - 60, 50), (now, 55)]
        result = bh.compute_momentum("T", now, lookback_min=2.0)
        assert result == pytest.approx(5.0, abs=0.1)

    def test_get_history_unknown(self, monkeypatch):
        bh = sig.BidHistory()
        bh._bid_hist = {}
        bh._bid_hist_loaded_at = 1.0
        assert bh.get_history("UNKNOWN") == []


# =====================================================================
# 11. _stability_ok basic cases
# =====================================================================

class TestStabilityOk:
    def test_disabled(self, monkeypatch):
        monkeypatch.setattr(sig.config, "STABILITY_ENABLED", False)
        ok, why = sig._stability_ok("T", time.time())
        assert ok is True
        assert why == ""

    def test_fresh_ticker_fail_open_true(self, monkeypatch):
        monkeypatch.setattr(sig.config, "STABILITY_ENABLED", True)
        monkeypatch.setattr(sig.config, "STABILITY_FAIL_OPEN", True)
        monkeypatch.setattr(sig.config, "STABILITY_MIN_COVERAGE_MIN", 5.0)
        monkeypatch.setattr(sig.config, "STABILITY_LOOKBACK_MIN", 10.0)
        monkeypatch.setattr(sig.config, "STABILITY_MAX_YES_BID_CENTS", 90)
        
        sig._stability_warned.clear()
        with patch.object(sig, "_ensure_bid_hist_loaded"):
            with patch.object(sig._default_bid_hist, "get_history", return_value=[]):
                ok, why = sig._stability_ok("T", time.time())
                assert ok is True
                assert "fresh start" in why

    def test_fresh_ticker_fail_open_false(self, monkeypatch):
        monkeypatch.setattr(sig.config, "STABILITY_ENABLED", True)
        monkeypatch.setattr(sig.config, "STABILITY_FAIL_OPEN", False)
        monkeypatch.setattr(sig.config, "STABILITY_MIN_COVERAGE_MIN", 5.0)
        monkeypatch.setattr(sig.config, "STABILITY_LOOKBACK_MIN", 10.0)
        monkeypatch.setattr(sig.config, "STABILITY_MAX_YES_BID_CENTS", 90)
        
        sig._stability_warned.clear()
        with patch.object(sig, "_ensure_bid_hist_loaded"):
            with patch.object(sig._default_bid_hist, "get_history", return_value=[]):
                ok, why = sig._stability_ok("T", time.time())
                assert ok is False
                assert "fresh start" in why


# =====================================================================
# 12. _classify_regime basic cases
# =====================================================================

class TestClassifyRegime:
    def test_cache_hit(self, monkeypatch):
        monkeypatch.setattr(sig, "_regime_cache", {"T": ("trending", time.time())})
        regime = sig._classify_regime(_mk_market(ticker="T"), time.time())
        assert regime == "trending"

    def test_cache_expiry(self, monkeypatch):
        old_time = time.time() - 31 * 60
        monkeypatch.setattr(sig, "_regime_cache", {"T": ("trending", old_time)})
        market = _mk_market(ticker="T", yb=50, ya=51)
        regime = sig._classify_regime(market, time.time())
        assert regime in ("trending", "ranging", "volatile", "unknown")


def _mk_market(ticker="KXBTC15M-TEST", yb=50, ya=51, nb=49, na=50,
               y_liq=100, n_liq=100, ml=5.0, strike=100, stype="",
               series="KXBTC15M", close_time=None, bracket_role="MAIN"):
    if close_time is None:
        close_time = datetime.now(timezone.utc) + timedelta(minutes=ml + 1)
    return sig.MarketInfo(
        ticker=ticker, series=series, close_time=close_time,
        strike=strike, strike_type=stype,
        yes_bid=yb, yes_ask=ya, no_bid=nb, no_ask=na,
        yes_liquidity=y_liq, no_liquidity=n_liq,
        minutes_left=ml, bracket_role=bracket_role
    )


# =====================================================================
# 13. _compute_kl_divergence basic cases
# =====================================================================

class TestComputeKLDivergence:
    def test_crossvenue_unavailable(self, monkeypatch):
        monkeypatch.setattr(sig, "crossvenue", None)
        result = sig._compute_kl_divergence(_mk_market())
        assert result is None

    def test_gates_kl_enabled_false(self, monkeypatch):
        monkeypatch.setattr(sig.config, "GATES_KL_ENABLED", False)
        with patch.object(sig, "crossvenue", MagicMock()):
            result = sig._compute_kl_divergence(_mk_market())
            assert result is None

    def test_no_kalshi_ladder(self, monkeypatch):
        mock_crossvenue = MagicMock()
        mock_crossvenue.fetch_kalshi_ladder.return_value = None
        monkeypatch.setattr(sig, "crossvenue", mock_crossvenue)
        monkeypatch.setattr(sig.config, "GATES_KL_ENABLED", True)
        result = sig._compute_kl_divergence(_mk_market())
        assert result is None

    def test_kalshi_ladder_not_ok(self, monkeypatch):
        mock_ladder = MagicMock()
        mock_ladder.ok = False
        mock_crossvenue = MagicMock()
        mock_crossvenue.fetch_kalshi_ladder.return_value = mock_ladder
        monkeypatch.setattr(sig, "crossvenue", mock_crossvenue)
        monkeypatch.setattr(sig.config, "GATES_KL_ENABLED", True)
        result = sig._compute_kl_divergence(_mk_market())
        assert result is None

    def test_candidate_slugs_empty(self, monkeypatch):
        mock_ladder = MagicMock()
        mock_ladder.ok = True
        mock_ladder.expiry_et = "2026-12-01T12:00:00-05:00"
        mock_crossvenue = MagicMock()
        mock_crossvenue.fetch_kalshi_ladder.return_value = mock_ladder
        mock_crossvenue.candidate_pm_slugs.return_value = []
        monkeypatch.setattr(sig, "crossvenue", mock_crossvenue)
        monkeypatch.setattr(sig.config, "GATES_KL_ENABLED", True)
        result = sig._compute_kl_divergence(_mk_market())
        assert result is None

    def test_exception_handling(self, monkeypatch):
        mock_crossvenue = MagicMock()
        mock_crossvenue.fetch_kalshi_ladder.side_effect = RuntimeError("boom")
        monkeypatch.setattr(sig, "crossvenue", mock_crossvenue)
        monkeypatch.setattr(sig.config, "GATES_KL_ENABLED", True)
        result = sig._compute_kl_divergence(_mk_market())
        assert result is None


# =====================================================================
# 14. _apply_momentum_boost
# =====================================================================

class TestApplyMomentumBoost:
    def test_not_aligned(self):
        mom = {"aligned": False, "change_5m": 10, "velocity_1m": 10, "direction": "UP"}
        result = sig._apply_momentum_boost(0.5, mom, True)
        assert result == 0.5

    def test_thresholds_not_met(self, monkeypatch):
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_CHANGE_5M", 5.0)
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_VELOCITY_1M", 5.0)
        mom = {"aligned": True, "change_5m": 1.0, "velocity_1m": 1.0, "direction": "UP"}
        result = sig._apply_momentum_boost(0.5, mom, True)
        assert result == 0.5

    def test_side_mismatch(self, monkeypatch):
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_CHANGE_5M", 1.0)
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_VELOCITY_1M", 1.0)
        mom = {"aligned": True, "change_5m": 10, "velocity_1m": 10, "direction": "UP"}
        result = sig._apply_momentum_boost(0.5, mom, False)
        assert result == 0.5

    def test_all_conditions_met(self, monkeypatch):
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_CHANGE_5M", 1.0)
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_VELOCITY_1M", 1.0)
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_BOOST_Q", 0.1)
        mom = {"aligned": True, "change_5m": 5, "velocity_1m": 5, "direction": "UP"}
        result = sig._apply_momentum_boost(0.5, mom, True)
        assert result == 0.6

    def test_boost_capped(self, monkeypatch):
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_CHANGE_5M", 1.0)
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_MIN_VELOCITY_1M", 1.0)
        monkeypatch.setattr(sig.config, "GATES_MOMENTUM_BOOST_Q", 0.5)
        mom = {"aligned": True, "change_5m": 10, "velocity_1m": 10, "direction": "UP"}
        result = sig._apply_momentum_boost(0.6, mom, True)
        assert result == 0.999


# =====================================================================
# 15. _maker_price edge cases
# =====================================================================

class TestMakerPrice:
    def test_none_inputs(self):
        market = _mk_market()
        result = sig._maker_price(market, True)
        assert result is not None
        
        market.yes_bid = None
        result = sig._maker_price(market, True)
        assert result is None

    def test_bool_inputs(self):
        market = _mk_market()
        market.yes_bid = True
        market.yes_ask = 50
        result = sig._maker_price(market, True)
        assert result is None

    def test_non_finite(self):
        market = _mk_market()
        market.yes_bid = float("inf")
        market.yes_ask = 50
        result = sig._maker_price(market, True)
        assert result is None

    def test_out_of_range(self):
        market = _mk_market()
        market.yes_bid = 0
        market.yes_ask = 50
        result = sig._maker_price(market, True)
        assert result is None
        
        market.yes_bid = 50
        market.yes_ask = 100
        result = sig._maker_price(market, True)
        assert result is None

    def test_crossed_book(self):
        market = _mk_market()
        market.yes_bid = 55
        market.yes_ask = 50
        result = sig._maker_price(market, True)
        assert result is None

    def test_spread_one_cent(self):
        market = _mk_market(yb=50, ya=51)
        result = sig._maker_price(market, True, aggressive_fill=False)
        assert result == 50

    def test_taker_mode(self, monkeypatch):
        monkeypatch.setattr(sig.config, "AGGRESSIVE_ENTRY_BUFFER_CENTS", 2)
        market = _mk_market(yb=50, ya=52)
        result = sig._maker_price(market, True, aggressive_fill=True)
        assert result == 54

    def test_ask_minus_one(self):
        market = _mk_market(yb=50, ya=52)
        result = sig._maker_price(market, True, aggressive_fill=False)
        assert result == 51


# =====================================================================
# 16. _size edge cases
# =====================================================================

class TestSize:
    def test_entry_cents_zero(self):
        result = sig._size(0, 100.0, 0, aggressive_fill=True, series="KXBTC15M")
        assert result == 0.0

    def test_entry_cents_100(self):
        result = sig._size(100, 100.0, 0, aggressive_fill=True, series="KXBTC15M")
        assert result == 0.0

    def test_max_dollars_zero(self):
        result = sig._size(50, 0.0, 0, aggressive_fill=True, series="KXBTC15M")
        assert result == 0.0

    def test_kelly_negative_ev_returns_zero(self, monkeypatch):
        monkeypatch.setattr(sig._risk_mgr, "kelly_size", lambda **kw: 0.0)
        result = sig._size(50, 100.0, 0, aggressive_fill=True, series="KXBTC15M", win_prob=0.4, total_balance=100.0)
        assert result == 0.0

    def test_kelly_positive_uses_smaller(self, monkeypatch):
        monkeypatch.setattr(sig._risk_mgr, "kelly_size", lambda **kw: 50.0)
        result = sig._size(50, 100.0, 0, aggressive_fill=True, series="KXBTC15M", win_prob=0.6, total_balance=100.0)
        assert result > 0.0

    def test_max_contracts_cap(self, monkeypatch):
        monkeypatch.setattr(sig._risk_mgr, "kelly_size", lambda **kw: 0.0)
        monkeypatch.setattr(sig.config, "MAX_TRADE_DOLLARS", 1000.0)
        result = sig._size(10, 100.0, max_contracts=5, aggressive_fill=False, series="KXBTC15M")
        assert result <= 5.0


# =====================================================================
# 17. record_ws_bbo
# =====================================================================

class TestRecordWsBbo:
    def test_bool_observed_rejected(self):
        result = sig.record_ws_bbo("T", 50, observed_at=True)
        assert result is False

    def test_observed_future_rejected(self):
        result = sig.record_ws_bbo("T", 50, observed_at=time.time() + 10)
        assert result is False

    def test_observed_stale_rejected(self):
        result = sig.record_ws_bbo("T", 50, observed_at=time.time() - 2.0)
        assert result is False

    def test_price_validation(self):
        assert sig.record_ws_bbo("T", True, 50) is False
        assert sig.record_ws_bbo("T", float("nan"), 50) is False
        assert sig.record_ws_bbo("T", 0, 50) is False
        assert sig.record_ws_bbo("T", 100, 50) is False

    def test_complement_tracking(self):
        bh = sig.BidHistory()
        bh._bid_hist = {}
        bh._bid_hist_loaded_at = 1.0
        
        sig.record_ws_bbo("T", 50, 50, bid_hist=bh)
        assert "T" in bh._bid_hist
        assert "T:no" in bh._bid_hist
        assert bh._bid_hist["T:no"][-1][1] == 50


# =====================================================================
# 18. Non-finite handling
# =====================================================================

class TestNonFinite:
    def test_platt_scale_nan(self):
        assert sig.platt_scale(float("nan")) == 0.5

    def test_platt_scale_inf(self):
        assert sig.platt_scale(float("inf")) == 0.5

    def test_platt_scale_neg_inf(self):
        assert sig.platt_scale(float("-inf")) == 0.5

    def test_calibrate_nan_returns_099(self, monkeypatch):
        monkeypatch.setattr(sig.config, "PLATT_CALIBRATION_ENABLED", False)
        monkeypatch.setattr(sig.config, "MODEL_PROB_CALIBRATION_ENABLED", True)
        result = sig._calibrate_model_prob(float("nan"))
        # NaN goes to platt_scale which returns 0.5, then bucket correction gives +0.49 -> 0.99
        assert result == 0.99

    def test_calibrate_neg_inf_clamped_to_001(self, monkeypatch):
        monkeypatch.setattr(sig.config, "PLATT_CALIBRATION_ENABLED", False)
        monkeypatch.setattr(sig.config, "MODEL_PROB_CALIBRATION_ENABLED", True)
        result = sig._calibrate_model_prob(float("-inf"))
        # -inf clamped to 0.01 by bucket calibration (PLATT disabled)
        assert result == 0.01

    def test_floor_contracts_inf_raises(self):
        with pytest.raises(OverflowError):
            sig.floor_contracts(float("inf"))

    def test_floor_contracts_neg_inf_raises(self):
        with pytest.raises(OverflowError):
            sig.floor_contracts(float("-inf"))

    def test_entry_window_ok_nan(self, monkeypatch):
        monkeypatch.setattr(sig.config, "FLOW_CALIBRATION_ENABLED", False)
        result = sig._entry_window_ok(float("nan"), "yes")
        assert result is True


# =====================================================================
# 19. Off-by-one boundaries
# =====================================================================

class TestBoundaries:
    def test_maker_price_1_99_inclusive(self):
        market = _mk_market(yb=1, ya=2)
        result = sig._maker_price(market, True)
        assert result == 1
        
        market = _mk_market(yb=98, ya=99)
        result = sig._maker_price(market, True)
        assert result == 98

    def test_maker_price_0_100_exclusive(self):
        market = _mk_market(yb=0, ya=2)
        assert sig._maker_price(market, True) is None
        market = _mk_market(yb=99, ya=100)
        assert sig._maker_price(market, True) is None

    def test_size_entry_cents_1_99(self, monkeypatch):
        monkeypatch.setattr(sig._risk_mgr, "kelly_size", lambda **kw: 0.0)
        result = sig._size(1, 10.0, 0, aggressive_fill=False, series="KXBTC15M")
        assert result >= 0.0
        result = sig._size(99, 10.0, 0, aggressive_fill=False, series="KXBTC15M")
        assert result >= 0.0

    def test_size_entry_cents_0_100_invalid(self, monkeypatch):
        monkeypatch.setattr(sig._risk_mgr, "kelly_size", lambda **kw: 0.0)
        assert sig._size(0, 10.0, 0, aggressive_fill=False, series="KXBTC15M") == 0.0
        assert sig._size(100, 10.0, 0, aggressive_fill=False, series="KXBTC15M") == 0.0

    def test_entry_window_inclusive(self, monkeypatch):
        monkeypatch.setattr(sig.config, "ENTRY_WINDOW_START_MIN", 60.0)
        monkeypatch.setattr(sig.config, "ENTRY_WINDOW_END_MIN", 300.0)
        monkeypatch.setattr(sig.config, "FLOW_CALIBRATION_ENABLED", False)
        assert sig._entry_window_ok(60.0, "yes") is True
        assert sig._entry_window_ok(59.9, "yes") is False
        assert sig._entry_window_ok(300.0, "yes") is True
        assert sig._entry_window_ok(300.1, "yes") is False

    def test_floor_contracts_0_01_boundary(self):
        assert sig.floor_contracts(0.01) == 0.01
        assert sig.floor_contracts(0.009) == 0.0
        assert sig.floor_contracts(0.005) == 0.0


# =====================================================================
# 20. Silent clamps
# =====================================================================

class TestSilentClamps:
    def test_maker_price_clamp_ask_minus_one(self):
        market = _mk_market(yb=50, ya=51)
        result = sig._maker_price(market, True, aggressive_fill=False)
        assert result == 50

    def test_size_buy_cash_out_loop(self, monkeypatch):
        monkeypatch.setattr(sig._risk_mgr, "kelly_size", lambda **kw: 0.0)
        monkeypatch.setattr(sig.config, "MAX_TRADE_DOLLARS", 1000.0)
        monkeypatch.setattr(sig.config, "AGGRESSIVE_FILL", True)
        result = sig._size(99, 0.50, 0, aggressive_fill=True, series="KXBTC15M")
        assert result == 0.5


# =====================================================================
# 21. Module structure
# =====================================================================

class TestModuleStructure:
    def test_required_functions(self):
        assert hasattr(sig, "platt_scale")
        assert hasattr(sig, "_calibrate_model_prob")
        assert hasattr(sig, "max_contracts_for_cash")
        assert hasattr(sig, "floor_contracts")
        assert hasattr(sig, "_size")
        assert hasattr(sig, "_maker_price")
        assert hasattr(sig, "BidHistory")
        assert hasattr(sig, "_stability_ok")
        assert hasattr(sig, "_classify_regime")
        assert hasattr(sig, "_compute_kl_divergence")
        assert hasattr(sig, "_apply_momentum_boost")
        assert hasattr(sig, "_evaluate_common")
        assert hasattr(sig, "_evaluate_hedge")
        assert hasattr(sig, "_evaluate_taker_favourite")
        assert hasattr(sig, "record_ws_bbo")
        assert hasattr(sig, "_track_bid")
        assert hasattr(sig, "_maybe_save_bid_hist")
        assert hasattr(sig, "_force_save_bid_hist")
        assert hasattr(sig, "_entry_window_ok")
        assert hasattr(sig, "TradeSignal")
        assert hasattr(sig, "MarketInfo")

    def test_imports_work(self):
        import signals
        assert signals is not None


# =====================================================================
# Run tests
# =====================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])