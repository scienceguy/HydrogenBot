#!/usr/bin/env python3
"""Tests for tools/edge_search/d6_kelly_sizer.py (GAP64-14).

Covers: kelly_raw, size_position, kelly_fraction, position_cap,
taker_fee, maker_fee, _isfinite. DRY only: pure/mocked fixtures,
no live network/keys/services.
"""

import math
import sys

sys.path.insert(0, "/opt/HydrogenBot")

import pytest

from tools.edge_search.d6_kelly_sizer import (
    CALIBRATION_HAIRCUT,
    CAP_FULL,
    CAP_HIGHER,
    CAP_MICRO,
    KELLY_FULL,
    KELLY_HIGHER,
    KELLY_MICRO,
    MAKER_FEE,
    MIN_SAMPLES_FULL,
    MIN_SAMPLES_HIGHER,
    MIN_SAMPLES_ZERO,
    TAKER_FEE_COEFF,
    _isfinite,
    kelly_fraction,
    kelly_raw,
    maker_fee,
    position_cap,
    size_position,
    taker_fee,
)

# ---------------------------------------------------------------------------
# _isfinite
# ---------------------------------------------------------------------------


class TestIsFinite:
    def test_all_finite(self):
        assert _isfinite(1.0, 2.0, 3.0) is True

    def test_nan(self):
        assert _isfinite(math.nan) is False
        assert _isfinite(1.0, math.nan, 2.0) is False

    def test_inf(self):
        assert _isfinite(math.inf) is False
        assert _isfinite(-math.inf) is False
        assert _isfinite(1.0, math.inf) is False

    def test_empty(self):
        assert _isfinite() is True


# ---------------------------------------------------------------------------
# kelly_raw
# ---------------------------------------------------------------------------


class TestKellyRaw:
    def test_basic_positive(self):
        # f = (0.6 - 0.5) / (1 - 0.5) = 0.1 / 0.5 = 0.2
        # p_cal = 0.6 - 0.03 = 0.57 => (0.57 - 0.5) / 0.5 = 0.07 / 0.5 = 0.14
        result = kelly_raw(p=0.6, P=0.5)
        assert abs(result - 0.14) < 1e-10

    def test_no_haircut(self):
        result = kelly_raw(p=0.6, P=0.5, haircut=0.0)
        assert abs(result - 0.2) < 1e-10

    def test_negative_kelly(self):
        # p_cal < P => negative f
        result = kelly_raw(p=0.55, P=0.6)
        assert result <= 0.0

    def test_p_at_one(self):
        # p_cal = 1 - 0.03 = 0.97 < 1 => valid
        result = kelly_raw(p=1.0, P=0.5)
        assert result > 0

    def test_p_zero_or_negative_after_haircut(self):
        result = kelly_raw(p=0.02, P=0.5)
        assert result == 0.0  # p_cal = -0.01 <= 0

    def test_price_zero(self):
        result = kelly_raw(p=0.6, P=0.0)
        assert result == 0.0

    def test_price_one(self):
        result = kelly_raw(p=0.6, P=1.0)
        assert result == 0.0

    def test_nan_inputs(self):
        assert kelly_raw(p=math.nan, P=0.5) == 0.0
        assert kelly_raw(p=0.6, P=math.nan) == 0.0

    def test_inf_inputs(self):
        assert kelly_raw(p=math.inf, P=0.5) == 0.0
        assert kelly_raw(p=0.6, P=-math.inf) == 0.0

    def test_nan_haircut(self):
        assert kelly_raw(p=0.6, P=0.5, haircut=math.nan) == 0.0


# ---------------------------------------------------------------------------
# taker_fee / maker_fee
# ---------------------------------------------------------------------------


class TestFees:
    def test_taker_fee_basic(self):
        # 0.07 * 0.5 * 0.5 = 0.0175
        assert abs(taker_fee(0.5) - 0.0175) < 1e-10

    def test_taker_fee_zero_at_extremes(self):
        assert taker_fee(0.0) == 0.0
        assert taker_fee(1.0) == 0.0

    def test_taker_fee_nan(self):
        assert taker_fee(math.nan) == 0.0

    def test_maker_fee_zero(self):
        assert maker_fee() == 0.0


# ---------------------------------------------------------------------------
# kelly_fraction / position_cap
# ---------------------------------------------------------------------------


class TestKellyFraction:
    def test_zero_tier(self):
        assert kelly_fraction(0) == 0.0
        assert kelly_fraction(49) == 0.0

    def test_micro_tier(self):
        assert kelly_fraction(50) == KELLY_MICRO  # 0.125
        assert kelly_fraction(99) == KELLY_MICRO

    def test_full_tier(self):
        assert kelly_fraction(100) == KELLY_FULL  # 0.25
        assert kelly_fraction(199) == KELLY_FULL

    def test_higher_tier(self):
        assert kelly_fraction(200) == KELLY_HIGHER  # 0.50
        assert kelly_fraction(201) == KELLY_HIGHER


class TestPositionCap:
    def test_zero_tier_cap(self):
        assert position_cap(0) == 0.0
        assert position_cap(49) == 0.0

    def test_micro_tier_cap(self):
        assert position_cap(50) == CAP_MICRO  # 0.02
        assert position_cap(99) == CAP_MICRO

    def test_full_tier_cap(self):
        assert position_cap(100) == CAP_FULL  # 0.05
        assert position_cap(199) == CAP_FULL

    def test_higher_tier_cap(self):
        assert position_cap(200) == CAP_HIGHER  # 0.10
        assert position_cap(201) == CAP_HIGHER


# ---------------------------------------------------------------------------
# size_position
# ---------------------------------------------------------------------------


class TestSizePosition:
    def test_ok_micro_tier(self):
        # p=0.6, P=0.5, n=50 => micro tier, positive edge
        result = size_position(p=0.6, P=0.5, n_samples=50, bankroll=1000.0)
        assert result["tier"] == "micro"
        assert result["reason"] == "ok"
        assert result["position_fraction"] > 0
        assert result["position_dollars"] > 0
        assert result["raw_kelly"] > 0
        assert result["calibrated_kelly"] > 0
        assert result["fee"] > 0  # taker fee
        assert result["net_edge"] > 0

    def test_ok_full_tier(self):
        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=1000.0)
        assert result["tier"] == "full"
        assert result["reason"] == "ok"
        assert result["position_fraction"] > 0

    def test_ok_higher_tier(self):
        result = size_position(p=0.6, P=0.5, n_samples=200, bankroll=1000.0)
        assert result["tier"] == "higher"
        assert result["reason"] == "ok"
        assert result["position_fraction"] > 0

    def test_insufficient_samples(self):
        result = size_position(p=0.6, P=0.5, n_samples=49, bankroll=1000.0)
        assert result["tier"] == "zero"
        assert result["reason"].startswith("insufficient_samples")
        assert result["position_fraction"] == 0.0
        assert result["position_dollars"] == 0.0

    def test_non_finite_input(self):
        result = size_position(p=math.nan, P=0.5, n_samples=100, bankroll=1000.0)
        assert result["reason"] == "non_finite_input"
        assert result["position_fraction"] == 0.0

        result = size_position(p=0.6, P=math.inf, n_samples=100, bankroll=1000.0)
        assert result["reason"] == "non_finite_input"

        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=math.nan)
        assert result["reason"] == "non_finite_input"

    def test_invalid_bankroll(self):
        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=0.0)
        assert result["reason"] == "invalid_bankroll"

        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=-1.0)
        assert result["reason"] == "invalid_bankroll"

    def test_invalid_price(self):
        result = size_position(p=0.6, P=0.0, n_samples=100, bankroll=1000.0)
        assert result["reason"] == "invalid_price"

        result = size_position(p=0.6, P=1.0, n_samples=100, bankroll=1000.0)
        assert result["reason"] == "invalid_price"

    def test_no_edge_after_fees(self):
        # p == P => net_edge = -fee < 0
        result = size_position(p=0.5, P=0.5, n_samples=100, bankroll=1000.0)
        assert result["reason"] == "no_edge_after_fees"
        assert result["position_fraction"] == 0.0

    def test_negative_kelly_after_haircut(self):
        # net_edge > 0 but haircut pushes p_cal below P => kelly_raw <= 0
        # P=0.5 => fee=0.0175; need P+fee < p <= P+0.03 => 0.5175 < p <= 0.53
        result = size_position(p=0.52, P=0.5, n_samples=100, bankroll=1000.0)
        # p_cal = 0.49 < P=0.5 => negative kelly after haircut
        assert result["reason"] == "negative_kelly_after_haircut"
        assert result["position_fraction"] == 0.0

    def test_maker_fee(self):
        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=1000.0,
                               is_maker=True)
        assert result["fee"] == 0.0
        assert result["reason"] == "ok"
        assert result["position_fraction"] > 0

    def test_cap_enforced(self):
        # Very high edge but capped at tier cap
        result = size_position(p=0.99, P=0.01, n_samples=200, bankroll=1000.0)
        assert result["tier"] == "higher"
        # Cap is 10% of bankroll
        assert abs(result["position_fraction"] - CAP_HIGHER) < 1e-10
        assert abs(result["position_dollars"] - CAP_HIGHER * 1000.0) < 1e-6

    def test_position_fraction_non_negative(self):
        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=1000.0)
        assert result["position_fraction"] >= 0.0
        assert result["position_dollars"] >= 0.0

    def test_all_result_keys(self):
        result = size_position(p=0.6, P=0.5, n_samples=100, bankroll=1000.0)
        expected_keys = {
            "raw_kelly", "calibrated_kelly", "fee", "net_edge",
            "position_fraction", "position_dollars", "tier", "reason",
        }
        assert set(result.keys()) == expected_keys

    def test_bankroll_scales_dollars(self):
        r1 = size_position(p=0.6, P=0.5, n_samples=100, bankroll=100.0)
        r2 = size_position(p=0.6, P=0.5, n_samples=100, bankroll=200.0)
        assert abs(r2["position_dollars"] - 2 * r1["position_dollars"]) < 1e-10


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
