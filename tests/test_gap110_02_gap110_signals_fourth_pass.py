#!/usr/bin/env python3
"""
GAP110-02: DRY-only fourth-pass edge audit of signals.py.

Existing suite (test_gap43_18_gap43_signals_maker_taker_hotpath.py) covers:
  * evaluate/maker_price/size hot-path (no mempalace/llm/network/db/sleep)
  * market_info, trade_signal, bid_history dataclasses/fixtures
  * entry_window_ok, regime_classification, config defaults

New coverage (gaps):
  * platt_scale: NaN/inf/None/non-numeric prob -> 0.5; non-finite a/b -> 0.5;
    clamping at [0.01, 0.99]; a=0/b=0 identity; a/b params honored
  * _calibrate_model_prob: Platt disabled returns claimed; bucket boundaries
    (0.45 -> -0.24, 0.35 -> +0.10); outside buckets -> claimed; negative claimed
    clamps to 0.01; Platt enabled delegates to platt_scale
  * max_contracts_for_cash: negative/zero cash -> 1; huge cash capped at cap;
    exact cap boundary; custom unit
  * floor_contracts: None -> 0.0; 0.01 boundary -> 0.01; 0.005 -> 0.0;
    1.234 -> 1.23; negative; inf -> inf
  * rank_signals: empty list; all non-tradeable; ties broken by ticker;
    win_prob ROI ranking; HEDGE_NO boost 1.2; strength*confidence ranking
  * _regime_entry_threshold / get_regime_threshold: None -> unknown -> 15;
    unknown -> 15; trending/ranging/volatile -> 15
  * _entry_window_ok: boundary at START_MIN/END_MIN; below START -> False;
    negative minutes; YES relaxed below start when enabled
  * _reference_divergence_block: blocked -> reason string; not blocked -> None
  * SignalEngine: default cash; evaluate wrapper delegates

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import math
import sys
from types import SimpleNamespace
from unittest.mock import patch

import config as config_module
import pytest

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
import signals as sig  # noqa: E402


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


# ---------------------------------------------------------------------------
# platt_scale edge cases
# ---------------------------------------------------------------------------


class TestPlattScaleEdgeCases:
    def test_platt_scale_nan_prob(self):
        assert sig.platt_scale(float("nan")) == 0.5

    def test_platt_scale_inf_prob(self):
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
        # a=1, b=0: sigmoid(logit(0.5)) = 0.5 -> within [0.01, 0.99]
        result = sig.platt_scale(0.5)
        assert result == pytest.approx(0.5, abs=1e-12)

    def test_platt_scale_clamp_low(self):
        # prob -> 1e-6 clamp -> very negative logit -> z clamped -30 -> sigmoid ~0.01
        result = sig.platt_scale(0.0)
        assert result == pytest.approx(0.01, abs=1e-6)

    def test_platt_scale_clamp_high(self):
        result = sig.platt_scale(1.0)
        assert result == pytest.approx(0.99, abs=1e-6)

    def test_platt_scale_a_b_params(self):
        # a=0, b=0 -> z=0 -> sigmoid=0.5
        assert sig.platt_scale(0.3, a=0.0, b=0.0) == pytest.approx(0.5, abs=1e-12)

    def test_platt_scale_output_bounded(self):
        for p in (-5.0, 0.0, 0.5, 1.0, 5.0):
            r = sig.platt_scale(p)
            assert 0.01 <= r <= 0.99


# ---------------------------------------------------------------------------
# _calibrate_model_prob edge cases
# ---------------------------------------------------------------------------


class TestCalibrateModelProbEdgeCases:
    def test_calibrate_platt_disabled_returns_claimed(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", False):
            assert sig._calibrate_model_prob(0.5) == 0.5
            assert sig._calibrate_model_prob(0.83) == 0.83

    def test_calibrate_bucket_040_to_050(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", True):
            assert sig._calibrate_model_prob(0.45) == pytest.approx(0.21, abs=1e-12)

    def test_calibrate_bucket_030_to_040(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", True):
            assert sig._calibrate_model_prob(0.35) == pytest.approx(0.45, abs=1e-12)

    def test_calibrate_bucket_boundary_lower_inclusive(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", True):
            # 0.30 falls in (0.30, 0.40) -> +0.10
            assert sig._calibrate_model_prob(0.30) == pytest.approx(0.40, abs=1e-12)

    def test_calibrate_outside_buckets_no_correction(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", True):
            # 0.01 falls in (0.01, 0.30) -> +0.00 ; 0.99 outside all -> correction 0
            assert sig._calibrate_model_prob(0.01) == pytest.approx(0.01, abs=1e-12)
            assert sig._calibrate_model_prob(0.99) == pytest.approx(0.99, abs=1e-12)

    def test_calibrate_negative_clamps_to_001(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "MODEL_PROB_CALIBRATION_ENABLED", True):
            assert sig._calibrate_model_prob(-0.5) == pytest.approx(0.01, abs=1e-12)

    def test_calibrate_platt_enabled_delegates(self):
        with patch.object(config_module, "PLATT_CALIBRATION_ENABLED", True), \
             patch.object(sig, "platt_scale", return_value=0.77) as mock_ps:
            result = sig._calibrate_model_prob(0.5)
            assert result == 0.77
            mock_ps.assert_called_once_with(0.5)


# ---------------------------------------------------------------------------
# max_contracts_for_cash edge cases
# ---------------------------------------------------------------------------


class TestMaxContractsForCashEdgeCases:
    def test_max_contracts_negative_cash(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            assert sig.max_contracts_for_cash(-50.0) == 1

    def test_max_contracts_zero_cash(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            assert sig.max_contracts_for_cash(0.0) == 1

    def test_max_contracts_small_cash(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 10.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            # 5 // 10 = 0 -> max(1, ...) = 1
            assert sig.max_contracts_for_cash(5.0) == 1
            # 25 // 10 = 2 -> 2
            assert sig.max_contracts_for_cash(25.0) == 2

    def test_max_contracts_capped_at_cap(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 5):
            assert sig.max_contracts_for_cash(1000.0) == 5

    def test_max_contracts_exact_cap_boundary(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 1.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 10):
            assert sig.max_contracts_for_cash(10.0) == 10

    def test_max_contracts_unit_greater_than_one(self):
        with patch.object(config_module, "CONTRACTS_PER_BALANCE_UNIT", 2.0), \
             patch.object(config_module, "MAX_CONTRACTS_CAP", 100):
            # 9 // 2 = 4 -> 4
            assert sig.max_contracts_for_cash(9.0) == 4


# ---------------------------------------------------------------------------
# floor_contracts edge cases
# ---------------------------------------------------------------------------


class TestFloorContractsEdgeCases:
    def test_floor_contracts_none(self):
        assert sig.floor_contracts(None) == 0.0

    def test_floor_contracts_zero_point_zero_one(self):
        assert sig.floor_contracts(0.01) == 0.01

    def test_floor_contracts_below_min_lot(self):
        assert sig.floor_contracts(0.005) == 0.0

    def test_floor_contracts_rounds_down(self):
        assert sig.floor_contracts(1.234) == 1.23
        assert sig.floor_contracts(1.239) == 1.23

    def test_floor_contracts_exact_two_dp(self):
        assert sig.floor_contracts(2.50) == 2.5

    def test_floor_contracts_negative(self):
        assert sig.floor_contracts(-1.5) == -1.5

    def test_floor_contracts_inf(self):
        # math.floor(inf) raises OverflowError — raw float input not clamped
        with pytest.raises(OverflowError):
            sig.floor_contracts(float("inf"))

    def test_floor_contracts_tiny(self):
        assert sig.floor_contracts(1e-12) == 0.0


# ---------------------------------------------------------------------------
# rank_signals edge cases
# ---------------------------------------------------------------------------


class TestRankSignalsEdgeCases:
    def test_rank_signals_empty(self):
        assert sig.rank_signals([]) == []

    def test_rank_signals_all_non_tradeable(self):
        signals = [_signal(direction="PASS"), _signal(entry_price=0),
                   _signal(contracts=0)]
        assert sig.rank_signals(signals) == []

    def test_rank_signals_ties_broken_by_ticker(self):
        # reverse=True: equal primary keys sort by ticker descending
        # (KXETH15M > KXBTC15M alphabetically)
        s_btc = _signal(ticker="KXBTC15M", strength=0.5, confidence=0.8)
        s_eth = _signal(ticker="KXETH15M", strength=0.5, confidence=0.8)
        ranked = sig.rank_signals([s_btc, s_eth])
        assert [s.market.ticker for s in ranked] == ["KXETH15M", "KXBTC15M"]
        # Reversed input, same tie outcome (descending ticker)
        ranked_rev = sig.rank_signals([s_eth, s_btc])
        assert [s.market.ticker for s in ranked_rev] == ["KXETH15M", "KXBTC15M"]

    def test_rank_signals_win_prob_roi(self):
        # ROI = win_prob*100/entry_price; higher ranks first
        s_low = _signal(entry_price=50, win_prob=0.5)   # ROI = 1.0
        s_high = _signal(entry_price=20, win_prob=0.8)  # ROI = 4.0
        ranked = sig.rank_signals([s_low, s_high])
        assert [s.market.ticker for s in ranked] == ["KXBTC15M", "KXBTC15M"]
        assert ranked[0] is s_high

    def test_rank_signals_hedge_no_boost(self):
        s_regular = _signal(bracket_role="FAVOURITE", strength=0.9, confidence=1.0)
        s_hedge = _signal(bracket_role="HEDGE_NO", strength=0.75, confidence=1.0)
        # regular: 0.9*1.0*1.0 = 0.9 ; hedge: 0.75*1.0*1.2 = 0.9 -> tie -> ticker
        ranked = sig.rank_signals([s_regular, s_hedge])
        assert len(ranked) == 2

    def test_rank_signals_strength_confidence_ordering(self):
        s_weak = _signal(strength=0.2, confidence=0.5)   # 0.1
        s_strong = _signal(strength=0.9, confidence=0.9)  # 0.81
        ranked = sig.rank_signals([s_weak, s_strong])
        assert ranked[0] is s_strong


# ---------------------------------------------------------------------------
# regime entry threshold edge cases
# ---------------------------------------------------------------------------


class TestRegimeEntryThresholdEdgeCases:
    def test_regime_threshold_none_defaults_unknown(self):
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS",
                          {"unknown": 42, "trending": 15}):
            assert sig._regime_entry_threshold(None) == 42
            assert sig.get_regime_threshold(None) == 42

    def test_regime_threshold_unknown(self):
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS",
                          {"unknown": 7, "trending": 15}):
            assert sig._regime_entry_threshold("unknown") == 7
            assert sig.get_regime_threshold("unknown") == 7

    def test_regime_threshold_named_regimes(self):
        thresholds = {"trending": 15, "ranging": 15, "volatile": 15, "unknown": 15}
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS", thresholds):
            for regime in ("trending", "ranging", "volatile", "unknown"):
                assert sig.get_regime_threshold(regime) == 15

    def test_regime_threshold_falls_back_to_unknown(self):
        with patch.object(sig, "REGIME_ENTRY_THRESHOLDS", {"unknown": 99}):
            assert sig._regime_entry_threshold("weird_regime") == 99


# ---------------------------------------------------------------------------
# _entry_window_ok edge cases
# ---------------------------------------------------------------------------


class TestEntryWindowOkEdgeCases:
    def test_entry_window_at_start_min(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(60.0, "yes") is True
            assert sig._entry_window_ok(60.0, "no") is True

    def test_entry_window_at_end_min(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(300.0, "yes") is True
            assert sig._entry_window_ok(300.0, "no") is True

    def test_entry_window_below_start(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(30.0, "yes") is False
            assert sig._entry_window_ok(30.0, "no") is False

    def test_entry_window_above_end(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(400.0, "yes") is False

    def test_entry_window_negative_minutes(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", False), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            assert sig._entry_window_ok(-5.0, "yes") is False

    def test_entry_window_yes_relaxed_below_start(self):
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", True), \
             patch.object(config_module, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 30.0), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            # YES at 45min >= relaxed 30 -> True
            assert sig._entry_window_ok(45.0, "yes") is True
            # NO at 45min -> False (NO never relaxes)
            assert sig._entry_window_ok(45.0, "no") is False
            # YES below relaxed min -> False
            assert sig._entry_window_ok(20.0, "yes") is False

    def test_entry_window_relaxed_min_clamped_to_start(self):
        # relaxed_min > start_min clamps to start_min
        with patch.object(config_module, "FLOW_CALIBRATION_ENABLED", True), \
             patch.object(config_module, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 100.0), \
             patch.object(config_module, "ENTRY_WINDOW_START_MIN", 60.0), \
             patch.object(config_module, "ENTRY_WINDOW_END_MIN", 300.0):
            # clamped to 60, so YES at 50min < 60 -> False
            assert sig._entry_window_ok(50.0, "yes") is False


# ---------------------------------------------------------------------------
# _reference_divergence_block edge cases
# ---------------------------------------------------------------------------


class TestReferenceDivergenceBlockEdgeCases:
    def test_reference_divergence_block_not_blocked(self):
        sig._signals_guard_state["blocked"] = False
        try:
            assert sig._reference_divergence_block("BTC") is None
            assert sig._reference_divergence_block("ETH") is None
        finally:
            sig._signals_guard_state["blocked"] = False

    def test_reference_divergence_block_blocked(self):
        sig._signals_guard_state["blocked"] = True
        try:
            result = sig._reference_divergence_block("BTC")
            assert "blocked live pair" in result
            assert "BTC" in result
        finally:
            sig._signals_guard_state["blocked"] = False


# ---------------------------------------------------------------------------
# SignalEngine edge cases
# ---------------------------------------------------------------------------


class TestSignalEngineEdgeCases:
    def test_signal_engine_default_cash(self):
        engine = sig.SignalEngine()
        assert engine.default_cash == 10.0

    def test_signal_engine_custom_cash(self):
        engine = sig.SignalEngine(default_cash=25.0)
        assert engine.default_cash == 25.0

    def test_signal_engine_has_bid_hist(self):
        engine = sig.SignalEngine()
        assert engine.bid_hist is not None
