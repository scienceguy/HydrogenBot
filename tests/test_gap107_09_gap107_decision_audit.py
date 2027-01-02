"""GAP107-09: second-pass edge audit of decision.py.

Existing primary-surface coverage (not duplicated here):
  * tests/test_decision.py - None mids, watch/block thresholds, 99.999/50
    clamping, Brier None/below/at/above.
  * tests/test_gap45_04_gap45_decision_record_gate_wiring.py - KL None inputs,
    0.0/100.0 extreme, watch boundary, calibration fail/ok/none fallback.

New edges only, no duplicate test names:

PINNED GAPS
G1  Non-finite midpoints are accepted and can ALLOW with kl == 0.0:
    (inf, inf), (-inf, -inf) and (nan, 100.0) all clamp to identical bounds.
G2  Non-finite does not propagate as None: (nan, -inf) yields a finite
    meaningless divergence (measured 13.81548192693028) and blocks, so the
    allow/block verdict depends on which non-finite partner is paired.
G3  The calibration breaker fails open: nan and -0.1 both return ok=True
    ("calibrated") although nan is not a score and negative Brier is impossible.
G4  The KL threshold comparison is strict '>' but equality/off-by-one was
    never pinned: kl == threshold is neither warn nor block; one ULP below
    watch flips warn, one ULP below block flips block.
G5  make_decision with a non-numeric mid_yes and side=None raises TypeError
    (uncaught string comparison) instead of returning a block.
G6  Empty-string strike/minutes_left are silently coerced to 0.0 by
    'float(x or 0.0)', masking malformed market data.
G7  Non-numeric strike/minutes_left raise ValueError (uncaught) instead of a
    decision result/block.

BOUNDARY PINS (correct clamping, not gaps)
B1  Negative and huge mids clamp to eps/1-eps and block with a finite KL.
B2  None midpoints (both None) return (None, False, False).
"""
import math
import pytest
from unittest.mock import patch

import config
import decision
from decision import (
    DecisionInput,
    evaluate_calibration,
    evaluate_kl_health,
    make_decision,
)
from fair_value import FairValueResult


class _Market:
    ticker = "KXBTC15M-TEST"
    strike = 95000.0
    minutes_left = 8.0
    series = "KXBTC15M"
    mid_yes = 95


def _fv_result():
    return FairValueResult(
        p_hat=0.6,
        p_hat_lower=0.55,
        p_hat_upper=0.65,
        maker_entry_price_cents=90,
        maker_fill_prob=0.5,
        maker_fee=0.0,
        maker_ev=0.02,
        maker_net_ev=0.01,
        taker_entry_price_cents=95,
        taker_fee=0.005,
        taker_ev=0.015,
        taker_net_ev=0.015,
        recommended_path="maker",
        recommended_entry_price=90,
        recommended_ev=0.01,
    )


def _run_fv(monkeypatch, market, side=None, captured=None):
    """Run make_decision with the gate and fair-value stages stubbed out."""
    monkeypatch.setattr(config, "GATES_ENABLED", False)
    monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", True)
    monkeypatch.setattr(config, "FAIR_VALUE_MIN_EV", 0.001)
    monkeypatch.setattr(config, "GATES_KL_ENABLED", False)
    monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", False)

    def fake_fv(inp):
        if captured is not None:
            captured.append(inp)
        return _fv_result()

    with patch("decision.fair_value.compute_fair_value", side_effect=fake_fv):
        return make_decision(DecisionInput(market=market, side=side))


class TestKlNonFinite:
    def test_non_finite_midpoints_can_allow_with_zero_divergence(self):
        # G1
        for kalshi_mid, polymarket_mid in [
            (float("inf"), float("inf")),
            (float("-inf"), float("-inf")),
            (float("nan"), 100.0),
        ]:
            kl, warn, block = evaluate_kl_health(kalshi_mid, polymarket_mid)
            assert kl == 0.0
            assert warn is False
            assert block is False

    def test_nan_with_negative_infinity_blocks_with_finite_garbage(self):
        # G2
        kl, warn, block = evaluate_kl_health(float("nan"), float("-inf"))
        assert kl is not None
        assert kl == 13.81548192693028  # measured; nan does not propagate
        assert warn is True
        assert block is True


class TestCalibrationOutOfRange:
    def test_nan_brier_passes_as_calibrated(self):
        # G3
        ok, reason = evaluate_calibration(float("nan"), 0.20)
        assert ok is True
        assert "calibrated" in reason

    def test_negative_brier_passes_as_calibrated(self):
        # G3
        ok, reason = evaluate_calibration(-0.1, 0.20)
        assert ok is True
        assert "calibrated" in reason


class TestKlThresholdBoundary:
    def test_equality_is_not_warn_or_block_and_ulp_flips(self, monkeypatch):
        # G4
        base_kl, _, _ = evaluate_kl_health(95.0, 90.0)

        monkeypatch.setattr(config, "GATES_KL_WATCH_THRESHOLD", base_kl)
        monkeypatch.setattr(config, "GATES_KL_BLOCK_THRESHOLD", base_kl)
        kl, warn, block = evaluate_kl_health(95.0, 90.0)
        assert kl == base_kl
        assert warn is False
        assert block is False

        monkeypatch.setattr(
            config, "GATES_KL_WATCH_THRESHOLD", base_kl * (1.0 - 1e-12)
        )
        monkeypatch.setattr(
            config, "GATES_KL_BLOCK_THRESHOLD", base_kl * (1.0 + 1e-12)
        )
        kl, warn, block = evaluate_kl_health(95.0, 90.0)
        assert warn is True
        assert block is False

        monkeypatch.setattr(
            config, "GATES_KL_BLOCK_THRESHOLD", base_kl * (1.0 - 1e-12)
        )
        kl, warn, block = evaluate_kl_health(95.0, 90.0)
        assert warn is True
        assert block is True


class TestKlOutOfRange:
    def test_negative_and_huge_mids_clamp_and_block(self):
        # B1
        for kalshi_mid, polymarket_mid in [
            (-5.0, 50.0),
            (150.0, 50.0),
            (-1000.0, 50.0),
            (1000.0, 50.0),
        ]:
            kl, warn, block = evaluate_kl_health(kalshi_mid, polymarket_mid)
            assert kl is not None
            assert math.isfinite(kl)
            assert warn is True
            assert block is True


class TestMakeDecisionMalformedMarket:
    def test_non_numeric_mid_yes_raises_type_error(self, monkeypatch):
        # G5
        for mid in ("", "abc"):
            market = _Market()
            market.mid_yes = mid
            with pytest.raises(TypeError):
                _run_fv(monkeypatch, market)

    def test_empty_strike_minutes_left_coerced_to_zero(self, monkeypatch):
        # G6
        market = _Market()
        market.strike = ""
        market.minutes_left = ""
        captured = []
        result = _run_fv(monkeypatch, market, captured=captured)
        assert result.allow is True
        assert len(captured) == 1
        assert captured[0].strike == 0.0
        assert captured[0].minutes_left == 0.0

    @pytest.mark.parametrize("field", ["strike", "minutes_left"])
    def test_non_numeric_strike_minutes_left_raises_value_error(
        self, monkeypatch, field
    ):
        # G7
        market = _Market()
        setattr(market, field, "abc")
        with pytest.raises(ValueError):
            _run_fv(monkeypatch, market)


class TestKlNull:
    def test_both_none_midpoints_return_no_divergence(self):
        # B2
        kl, warn, block = evaluate_kl_health(None, None)
        assert kl is None
        assert warn is False
        assert block is False