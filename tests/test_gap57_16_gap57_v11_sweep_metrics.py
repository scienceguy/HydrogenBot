#!/usr/bin/env python3
"""GAP57-16: tools/v11_sweep_metrics.py - v11 walk-forward metrics contract.

Pure module: no DB, files, network, venue, or config access. Every test here
uses in-memory fixtures only (no repo data, no live network/keys/services).

Covered:
  * profit_factor: None when there are no P&L values or no losses (never an
    infinite edge), None skipped, bool/non-numeric raises TypeError, generators
    work, ratio is gross profit / gross loss
  * max_drawdown_pct: None on <2 points, 0.0 on a flat curve, running-peak
    formula (min drawdown from the running high), None when the starting peak
    is zero, generators work, bool/non-numeric raises TypeError
  * win_rate: None on empty, strict bool input (int/str raise TypeError),
    generator support
  * band_win_rate: (None, 0) on empty trades or no trade inside the band,
    inclusive bounds [low, high], custom bounds, missing keys -> ValueError,
    non-dict / non-numeric price / non-bool won -> TypeError
  * meets_v11_acceptance: exact five failure messages and their order, strict
    thresholds (pnl > 0, PF > 1.25, band rate >= 0.84, trades >= 50 int, MDD
    < 0.025), missing/None/bool/float/string fail, extra keys ignored

DRY-only: pure/mocked fixtures, no live network/keys/services. No production
edits.
"""

from __future__ import annotations

import pytest

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import v11_sweep_metrics as M  # noqa: E402

# A metrics dict that passes every v11 acceptance criterion.
PASS_METRICS = {
    "pnl_pct": 0.05,
    "profit_factor": 2.0,
    "band_win_rate": 0.90,
    "trades": 100,
    "max_drawdown_pct": -0.01,
}


def _trade(price, won):
    return {"entry_price": price, "won": won}


# ---------------------------------------------------------------------------
# profit_factor
# ---------------------------------------------------------------------------


class TestProfitFactor:
    def test_empty_returns_none(self):
        assert M.profit_factor([]) is None

    def test_all_none_returns_none(self):
        assert M.profit_factor([None, None]) is None

    def test_no_losses_returns_none_instead_of_infinite(self):
        # Profit factor is undefined with zero gross loss; it must not read as
        # an infinite edge.
        assert M.profit_factor([1.0, 2.0, 3.0]) is None
        assert M.profit_factor([0.0]) is None
        assert M.profit_factor([5.0, 0.0]) is None

    def test_gross_profit_over_gross_loss(self):
        # (1 + 3) / (2 + 4) = 0.6666...
        assert M.profit_factor([1.0, -2.0, 3.0, -4.0]) == pytest.approx(4.0 / 6.0)

    def test_mixed_int_and_float_is_accepted(self):
        assert M.profit_factor([2, -4]) == pytest.approx(0.5)

    def test_none_values_are_skipped(self):
        assert M.profit_factor([None, 2.0, -1.0]) == pytest.approx(2.0)

    def test_generator_input_is_supported(self):
        assert M.profit_factor(v for v in [2.0, -4.0]) == pytest.approx(0.5)

    @pytest.mark.parametrize("bad", [True, False, "1.0", [1.0], {"p": 1.0}])
    def test_non_numeric_raises_typeerror(self, bad):
        with pytest.raises(TypeError):
            M.profit_factor([bad, -1.0])

    def test_bool_is_not_treated_as_one(self):
        # bool is a subclass of int, so this must be rejected explicitly.
        with pytest.raises(TypeError, match="bool"):
            M.profit_factor([True, -1.0])


# ---------------------------------------------------------------------------
# max_drawdown_pct
# ---------------------------------------------------------------------------


class TestMaxDrawdown:
    def test_empty_and_single_point_return_none(self):
        assert M.max_drawdown_pct([]) is None
        assert M.max_drawdown_pct([100.0]) is None

    def test_flat_curve_has_zero_drawdown(self):
        assert M.max_drawdown_pct([100.0, 100.0, 100.0]) == 0.0

    def test_uses_running_peak_not_first_value(self):
        # Peak 100 -> 50 (-50), then 200 becomes the peak, 150 is -25.
        # The running peak matters: with the first value only, the result
        # would be different.
        assert M.max_drawdown_pct([100.0, 50.0, 200.0, 150.0]) == pytest.approx(-50.0)

    def test_recovery_does_not_reduce_the_drawdown(self):
        # Worst drawdown is -10 at the 90 dip; later recovery to 110 is not.
        assert M.max_drawdown_pct([100.0, 90.0, 110.0]) == pytest.approx(-10.0)

    def test_starting_at_zero_returns_none(self):
        # Documented: peak zero must not silently read as a 0% drawdown.
        assert M.max_drawdown_pct([0.0, 100.0, 50.0]) is None
        assert M.max_drawdown_pct([0.0, 0.0]) is None

    def test_generator_input_is_supported(self):
        assert M.max_drawdown_pct(v for v in [100.0, 80.0]) == pytest.approx(-20.0)

    @pytest.mark.parametrize("bad", [True, "100", None, [1.0]])
    def test_non_numeric_raises_typeerror(self, bad):
        with pytest.raises(TypeError, match="equity"):
            M.max_drawdown_pct([100.0, bad])


# ---------------------------------------------------------------------------
# win_rate
# ---------------------------------------------------------------------------


class TestWinRate:
    def test_empty_returns_none(self):
        assert M.win_rate([]) is None

    def test_basic_ratio(self):
        assert M.win_rate([True, False, True, True]) == pytest.approx(0.75)

    def test_single_loss_is_zero(self):
        assert M.win_rate([False]) == 0.0

    def test_generator_input_is_supported(self):
        assert M.win_rate(v for v in [True, True]) == 1.0

    @pytest.mark.parametrize("bad", [1, 0, "true", None, 1.0])
    def test_non_bool_raises_typeerror(self, bad):
        with pytest.raises(TypeError, match="bool"):
            M.win_rate([bad])


# ---------------------------------------------------------------------------
# band_win_rate
# ---------------------------------------------------------------------------


class TestBandWinRate:
    def test_empty_trades_returns_none_zero(self):
        assert M.band_win_rate([]) == (None, 0)

    def test_no_trade_inside_band_returns_none_zero(self):
        assert M.band_win_rate([_trade(0.5, True), _trade(0.9, False)]) == (None, 0)

    def test_bounds_are_inclusive(self):
        # 0.72 and 0.83 are selected; 0.719999 and 0.830001 are not.
        trades = [
            _trade(0.72, True),
            _trade(0.83, False),
            _trade(0.719999, True),
            _trade(0.830001, True),
        ]
        rate, selected = M.band_win_rate(trades)
        assert rate == pytest.approx(0.5)
        assert selected == 2

    def test_custom_bounds(self):
        trades = [_trade(0.5, True), _trade(0.9, False), _trade(0.45, True)]
        rate, selected = M.band_win_rate(trades, 0.45, 0.95)
        assert rate == pytest.approx(2 / 3)
        assert selected == 3

    def test_all_selected_wins_is_one(self):
        rate, selected = M.band_win_rate([_trade(0.8, True), _trade(0.81, True)])
        assert rate == 1.0
        assert selected == 2

    def test_missing_required_key_raises_valueerror(self):
        with pytest.raises(ValueError, match="entry_price and won"):
            M.band_win_rate([{"entry_price": 0.8}])

    @pytest.mark.parametrize("bad", [1, 0, "trade", None, [1.0]])
    def test_non_dict_raises_typeerror(self, bad):
        with pytest.raises(TypeError, match="dicts"):
            M.band_win_rate([bad])

    @pytest.mark.parametrize("bad_price", ["0.8", True, None, [0.8]])
    def test_non_numeric_price_raises_typeerror(self, bad_price):
        with pytest.raises(TypeError, match="entry_price"):
            M.band_win_rate([{"entry_price": bad_price, "won": True}])

    @pytest.mark.parametrize("bad_won", [1, 0, "true", None, 1.0])
    def test_non_bool_won_raises_typeerror(self, bad_won):
        with pytest.raises(TypeError, match="won"):
            M.band_win_rate([{"entry_price": 0.8, "won": bad_won}])


# ---------------------------------------------------------------------------
# meets_v11_acceptance
# ---------------------------------------------------------------------------


class TestMeetsV11Acceptance:
    def test_passing_metrics_is_true_with_no_failures(self):
        ok, failures = M.meets_v11_acceptance(dict(PASS_METRICS))
        assert ok is True
        assert failures == []

    def test_empty_dict_fails_all_five_in_fixed_order(self):
        ok, failures = M.meets_v11_acceptance({})
        assert ok is False
        assert failures == [
            "pnl_pct_must_be_gt_0",
            "profit_factor_must_be_gt_1.25",
            "band_win_rate_must_be_gte_0.84",
            "trades_must_be_gte_50",
            "max_drawdown_pct_must_be_lt_0.025",
        ]

    def test_none_values_fail_all_five(self):
        ok, failures = M.meets_v11_acceptance({k: None for k in PASS_METRICS})
        assert ok is False
        assert failures == [
            "pnl_pct_must_be_gt_0",
            "profit_factor_must_be_gt_1.25",
            "band_win_rate_must_be_gte_0.84",
            "trades_must_be_gte_50",
            "max_drawdown_pct_must_be_lt_0.025",
        ]

    def test_missing_only_one_key_fails_only_that_one(self):
        metrics = dict(PASS_METRICS)
        del metrics["trades"]
        ok, failures = M.meets_v11_acceptance(metrics)
        assert ok is False
        assert failures == ["trades_must_be_gte_50"]

    @pytest.mark.parametrize(
        "pnl", [0.0, -0.01, "0.05", True, False, None, [0.05]]
    )
    def test_pnl_must_be_numeric_and_strictly_positive(self, pnl):
        ok, failures = M.meets_v11_acceptance({**PASS_METRICS, "pnl_pct": pnl})
        assert ok is False
        assert failures == ["pnl_pct_must_be_gt_0"]

    def test_profit_factor_must_exceed_one_point_two_five(self):
        ok, failures = M.meets_v11_acceptance({**PASS_METRICS, "profit_factor": 1.25})
        assert ok is False
        assert failures == ["profit_factor_must_be_gt_1.25"]

    def test_profit_factor_just_above_threshold_passes(self):
        ok, failures = M.meets_v11_acceptance(
            {**PASS_METRICS, "profit_factor": 1.2500001}
        )
        assert ok is True
        assert failures == []

    def test_band_win_rate_boundary_is_inclusive(self):
        ok, failures = M.meets_v11_acceptance(
            {**PASS_METRICS, "band_win_rate": 0.84}
        )
        assert ok is True
        assert failures == []

    def test_band_win_rate_below_boundary_fails(self):
        ok, failures = M.meets_v11_acceptance(
            {**PASS_METRICS, "band_win_rate": 0.839999}
        )
        assert ok is False
        assert failures == ["band_win_rate_must_be_gte_0.84"]

    @pytest.mark.parametrize("trades", [49, 50.0, True, False, "100", None])
    def test_trades_must_be_int_at_least_fifty(self, trades):
        ok, failures = M.meets_v11_acceptance({**PASS_METRICS, "trades": trades})
        assert ok is False
        assert failures == ["trades_must_be_gte_50"]

    def test_trades_exactly_fifty_passes(self):
        ok, failures = M.meets_v11_acceptance({**PASS_METRICS, "trades": 50})
        assert ok is True
        assert failures == []

    @pytest.mark.parametrize(
        "dd", [0.025, 0.03, True, "0.01", None]
    )
    def test_drawdown_must_be_numeric_and_below_two_and_a_half_percent(
        self, dd
    ):
        ok, failures = M.meets_v11_acceptance(
            {**PASS_METRICS, "max_drawdown_pct": dd}
        )
        assert ok is False
        assert failures == ["max_drawdown_pct_must_be_lt_0.025"]

    def test_drawdown_at_or_below_zero_passes(self):
        ok, failures = M.meets_v11_acceptance(
            {**PASS_METRICS, "max_drawdown_pct": 0.0}
        )
        assert ok is True
        assert failures == []

    def test_extra_keys_are_ignored(self):
        ok, failures = M.meets_v11_acceptance({**PASS_METRICS, "junk": object()})
        assert ok is True
        assert failures == []

    def test_each_failure_message_matches_its_constant(self):
        # The message strings are the audit contract; they must stay in sync
        # with the thresholds they describe.
        assert M.FAIL_PNL_PCT == "pnl_pct_must_be_gt_0"
        assert M.FAIL_PROFIT_FACTOR == "profit_factor_must_be_gt_1.25"
        assert M.FAIL_BAND_WIN_RATE == "band_win_rate_must_be_gte_0.84"
        assert M.FAIL_TRADES == "trades_must_be_gte_50"
        assert M.FAIL_DRAWDOWN == "max_drawdown_pct_must_be_lt_0.025"
        assert M.ACCEPT_PNL_PCT_GT == 0.0
        assert M.ACCEPT_PROFIT_FACTOR_GT == 1.25
        assert M.ACCEPT_BAND_WIN_RATE_GTE == 0.84
        assert M.ACCEPT_TRADES_GTE == 50
        assert M.ACCEPT_MAX_DRAWDOWN_PCT_LT == 0.025