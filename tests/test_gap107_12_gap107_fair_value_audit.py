#!/usr/bin/env python3
"""Edge audit for fair_value.py (GAP107-12).

DRY only. Pure/mocked fixtures; no live keys, network or services. ASCII only.

Existing coverage (NOT duplicated): test_fair_value.py (19) and
test_gap46_07 (38) already cover the GBM/ML blend math, both-model and
single-model uncertainty, the none-model default (0.5, 0.1), the fill model,
the maker/taker decision, the none path with missing prices, gate usage at
0.001/0.005/0.01/0.015, format, and invalid GBM inputs fail-closed.
Gaps filled here (new):
  1. blend_probabilities with a zero weight divides by zero (both weights 0,
     and one model present with its weight 0) - ZeroDivisionError, no guard.
  2. blend does not clamp a model probability out of [0, 1]: 1.5 yields
     p_hat 1.5 with lower 1.475 and upper clamped to 1.0; -0.5 stays -0.5.
  3. compute_gbm_prob_up with NaN/inf minutes or sigma is not fail-closed:
     returns 0.999 (max confidence) instead of 0.5 or NaN.
  4. side is an exact string match: "YES"/"Yes"/"foo"/"" silently take the
     NO branch (prices are the no-side prices, not the yes-side prices).
  5. side="no" uses the no-side prices and ignores any yes prices (mid and
     spread come from no_bid/no_ask).
  6. Missing prices -> "none" path on both sides: p_hat is preserved, prices
     are 0, mid/spread are None (no fabricated mid from a partial book).
  7. series=None skips the maker-fee lookup entirely (0.0) while the taker
     fee is still charged; a present series uses the maker fee.
  8. gate_ev_threshold is inclusive at equality (rec_ev == min_ev passes)
     and fails one ulp below.
  9. A zero bid is used as the maker price (0) but makes mid/spread None
     (falsy check), so the fill model silently falls back to the taker price.
  10. The __main__ quick-check exits 0 and prints the expected line.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

import fair_value as fv

REPO_ROOT = "/opt/HydrogenBot"
FVM = fv.FairValueInput


def _yes_no_prices(**overrides):
    base = dict(
        spot=100000.0,
        strike=95000.0,
        minutes_left=8.0,
        sigma_per_min=0.001,
        yes_bid=94,
        yes_ask=96,
        no_bid=4,
        no_ask=6,
        side="yes",
        series="KXBTC15M",
    )
    base.update(overrides)
    return FVM(**base)


class TestBlendZeroWeights:
    def test_both_weights_zero_raises_zero_division(self):
        # total_w = 0.0 -> ZeroDivisionError, not a fallback
        with pytest.raises(ZeroDivisionError):
            fv.blend_probabilities(0.8, 0.7, weight_gbm=0.0, weight_ml=0.0)

    def test_single_model_with_zero_weight_raises(self):
        # one model present but its only weight is 0 -> total_w == 0
        with pytest.raises(ZeroDivisionError):
            fv.blend_probabilities(0.8, None, weight_gbm=0.0, weight_ml=0.4)


class TestBlendDoesNotClampProb:
    def test_blend_out_of_range_stays_unclamped(self):
        p_hat, unc = fv.blend_probabilities(1.5, None)
        assert p_hat == 1.5
        assert unc == pytest.approx(0.025)
        p_hat_neg, _ = fv.blend_probabilities(-0.5, None)
        assert p_hat_neg == -0.5

    def test_compute_fair_value_p_hat_and_bounds_unclamped(self):
        r = fv.compute_fair_value(_yes_no_prices(gbm_prob_up=1.5))
        assert r.p_hat == 1.5
        assert r.p_hat_lower == pytest.approx(1.475)
        # upper is clamped by min(1.0, ...) - asymmetric with the lower bound
        assert r.p_hat_upper == 1.0


class TestGbmNonFinite:
    @pytest.mark.parametrize(
        "minutes,sigma",
        [
            (float("nan"), 0.01),
            (5.0, float("nan")),
            (float("inf"), 0.01),
        ],
    )
    def test_non_finite_inputs_return_max_confidence_not_fail_closed(
        self, minutes, sigma
    ):
        # NaN/inf pass the <= 0 guards and the NaN denom; the result is 0.999
        assert fv.compute_gbm_prob_up(100.0, 100.0, minutes, sigma) == 0.999


class TestSideCoercion:
    @pytest.mark.parametrize("side", ["YES", "Yes", "foo", ""])
    def test_non_exact_side_is_treated_as_no(self, side):
        # "YES"/"Yes"/"foo"/"" != "yes" -> NO branch: no-side prices
        r = fv.compute_fair_value(_yes_no_prices(side=side))
        assert r.maker_entry_price_cents == 6  # no_ask, not 94
        assert r.taker_entry_price_cents == 4  # no_bid, not 96

    def test_no_side_uses_no_prices_and_ignores_yes_prices(self):
        r = fv.compute_fair_value(_yes_no_prices(side="no"))
        assert r.maker_entry_price_cents == 6  # no_ask
        assert r.taker_entry_price_cents == 4  # no_bid
        assert r.mid_cents == pytest.approx(5.0)  # (4+6)/2
        assert r.bid_ask_spread_cents == pytest.approx(2.0)
        assert r.maker_entry_price_cents != 94  # yes_bid ignored


class TestMissingPricesNonePath:
    @pytest.mark.parametrize("side", ["yes", "no"])
    def test_missing_prices_none_path_preserves_p_hat(self, side):
        expected = fv.compute_gbm_prob_up(100000.0, 95000.0, 8.0, 0.001)
        r = fv.compute_fair_value(
            _yes_no_prices(
                side=side,
                yes_bid=None,
                yes_ask=None,
                no_bid=None,
                no_ask=None,
            )
        )
        assert r.recommended_path == "none"
        assert r.p_hat == pytest.approx(expected)
        assert r.p_hat_lower == pytest.approx(max(0.0, expected - 0.025))
        assert r.p_hat_upper == pytest.approx(min(1.0, expected + 0.025))
        assert r.maker_entry_price_cents == 0
        assert r.taker_entry_price_cents == 0
        assert r.mid_cents is None
        assert r.bid_ask_spread_cents is None


class TestSeriesNoneSkipsMakerFee:
    def test_series_none_skips_lookup_but_charges_taker(self, monkeypatch):
        calls = []

        def fake_maker(contracts, price_dollars, series=None):
            calls.append(series)
            return 0.123

        monkeypatch.setattr(fv.fees, "maker_fee_dollars", fake_maker)
        base = dict(
            spot=100000.0,
            strike=95000.0,
            minutes_left=8.0,
            sigma_per_min=0.001,
            yes_bid=94,
            yes_ask=96,
            no_bid=4,
            no_ask=6,
            side="yes",
        )

        r_none = fv.compute_fair_value(FVM(series=None, **base))
        assert r_none.maker_fee == 0.0
        assert calls == []  # series=None short-circuits: lookup never called

        r_series = fv.compute_fair_value(FVM(series="S", **base))
        assert r_series.maker_fee == 0.123
        assert calls == ["S"]

        # the taker fee is charged in both cases (not series-gated)
        assert r_none.taker_fee > 0
        assert r_series.taker_fee > 0


class TestGateInclusiveBoundary:
    def test_gate_passes_at_exact_equality_and_fails_one_ulp_below(self):
        result = fv.FairValueResult(
            p_hat=0.5,
            p_hat_lower=0.45,
            p_hat_upper=0.55,
            maker_entry_price_cents=0,
            maker_fill_prob=0.0,
            maker_fee=0.0,
            maker_ev=0.0,
            maker_net_ev=0.0,
            taker_entry_price_cents=0,
            taker_fee=0.0,
            taker_ev=0.0,
            taker_net_ev=0.0,
            recommended_path="taker",
            recommended_entry_price=0,
            recommended_ev=0.001,
        )
        assert fv.gate_ev_threshold(result, min_ev=0.001) is True
        assert fv.gate_ev_threshold(result, min_ev=0.0010001) is False


class TestZeroBidInconsistency:
    def test_zero_bid_is_maker_price_but_mid_and_spread_none(self):
        # yes_bid=0 is used as the maker price (0), but the mid/spread use a
        # falsy `if (bid and ask)` check, so they are None instead of 47.5/95
        r = fv.compute_fair_value(
            _yes_no_prices(yes_bid=0, yes_ask=95, no_bid=5, no_ask=100)
        )
        assert r.maker_entry_price_cents == 0
        assert r.taker_entry_price_cents == 95
        assert r.mid_cents is None
        assert r.bid_ask_spread_cents is None
        # fill model fell back to the taker price as its mid (0.75 branch)
        assert r.maker_fill_prob == 0.75


class TestCliMain:
    def test_main_quick_check_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, f"{REPO_ROOT}/fair_value.py"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0
        assert "FV p_hat=" in proc.stdout
        assert "rec=taker" in proc.stdout
        assert "Gate passes: True" in proc.stdout
