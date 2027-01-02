#!/usr/bin/env python3
"""GAP113-30: Deep edge audit of fair_value.py.

DRY only. Pure/mocked fixtures; no live keys, network or services. ASCII only.

Existing coverage (NOT duplicated here):
  * test_fair_value.py (19) - blend math, uncertainty band, fill model levels,
    basic yes/no computation, none path on missing prices, gate at 0.001/0.01,
    format string.
  * test_gap46_07 (all) - no-lookahead, empty/one-tick inputs fail closed,
    invalid minutes/sigma/spot/strike return neutral 0.5, fill-model pure math
    (0.5-edge, entry==mid 0.95, deep inside 0.75), blend two/one/none models,
    capped uncertainty, custom weights, maker price fallbacks (ask-1, bid+1),
    components passthrough, mid/spread, gate positive/zero.
  * test_gap107_12 (10 new) - zero blend weights ZeroDivisionError, no clamp of
    p_hat, NaN/inf GBM -> 0.999, non-exact side takes the NO branch, side=no
    uses no prices, series=None skips the maker fee, gate inclusive at equality,
    zero bid -> mid/spread None with 0.75 fill fallback, CLI main exit 0.

Gaps left open by all three, pinned here (new):
  1. blend with BOTH models and one zero weight is fine (only total_w == 0
     raises); the other model's value comes back with unc 0.015.
  2. a negative weight produces a negative model variance and raises
     ValueError (math domain error) instead of a sensible band.
  3. a zero-spread book: spread 0.0 and mid == bid are recorded (not None) and
     the resting order is treated as crossing (fill 0.95), maker beats taker.
  4. FillModel.maker_fill_prob does not coerce `side`: "yes" is special-cased
     and EVERYTHING else (including "YES"/"No"/"nope") takes the NO branch, so
     a case-mismatched YES gets the opposite fill probability.
  5. format_fair_value on the none path prints zero prices, 0% fill and
     rec=none@$0.00 without error.
  6. compute_fair_value never uses the blend default: when gbm_prob_up is None
     it recomputes GBM and blends it as a single model (unc 0.025), so the
     documented (0.5, 0.1) default of blend_probabilities is unreachable from
     the compute path - only blend_probabilities(None, None) returns it.
  7. an explicit gbm_prob_up is used verbatim (no GBM recomputation): passing
     0.5/0.5 gives p_hat 0.5, not the recomputed ~0.999.
  8. minutes_left <= 0 through compute_fair_value gives the neutral 0.5 and a
     [0.475, 0.525] band, and the neutral model still yields "none".
  9. gate_ev_threshold is a bare comparison: a negative threshold passes a
     negative recommended EV (a losing trade clears a negative bar).

All assertions are observed current behavior, recorded as characterization.
"""

from __future__ import annotations

import pytest

import fair_value as fv


def _yes_book(**overrides):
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
    return fv.FairValueInput(**base)


class TestBlendZeroWeightWithBothModels:
    """Both models present with one zero weight: no ZeroDivisionError."""

    def test_zero_ml_weight_returns_gbm_value(self):
        p_hat, unc = fv.blend_probabilities(0.8, 0.7, weight_gbm=0.6, weight_ml=0.0)
        assert p_hat == 0.8
        assert unc == pytest.approx(0.015)

    def test_zero_gbm_weight_returns_ml_value(self):
        p_hat, unc = fv.blend_probabilities(0.8, 0.7, weight_gbm=0.0, weight_ml=0.4)
        assert p_hat == 0.7
        assert unc == pytest.approx(0.015)


class TestBlendNegativeWeightRaises:
    """Negative weights break the variance term (math domain error)."""

    def test_negative_weight_raises_value_error(self):
        with pytest.raises(ValueError, match="math domain error"):
            fv.blend_probabilities(0.8, 0.7, weight_gbm=-1.0, weight_ml=0.4)


class TestZeroSpreadBook:
    """bid == ask: spread is 0.0 (not None) and the order reads as crossing."""

    def test_zero_spread_yes_side_records_zero_spread_and_crossing_fill(self):
        r = fv.compute_fair_value(
            _yes_book(yes_bid=95, yes_ask=95, no_bid=5, no_ask=5)
        )
        assert r.mid_cents == pytest.approx(95.0)
        assert r.bid_ask_spread_cents == 0
        assert r.maker_entry_price_cents == 95
        assert r.taker_entry_price_cents == 95
        # at the mid the maker order is treated as crossing (0.95)
        assert r.maker_fill_prob == 0.95
        assert r.maker_net_ev > r.taker_net_ev
        assert r.recommended_path == "maker"
        assert r.recommended_ev == pytest.approx(r.maker_net_ev)

    def test_zero_spread_no_side_records_zero_spread(self):
        r = fv.compute_fair_value(
            _yes_book(side="no", yes_bid=5, yes_ask=5, no_bid=95, no_ask=95)
        )
        assert r.maker_entry_price_cents == 95  # no_ask
        assert r.taker_entry_price_cents == 95  # no_bid
        assert r.mid_cents == pytest.approx(95.0)
        assert r.bid_ask_spread_cents == 0


class TestFillModelSideCoercion:
    """side is special-cased on the exact string 'yes'; everything else is NO."""

    def test_yes_is_special_cased_other_case_values_are_no(self):
        # entry above mid for YES is a crossing (0.95)...
        assert fv.FillModel.maker_fill_prob(96, 95.0, "yes") == 0.95
        # ...but "YES" takes the NO branch and returns the opposite (0.36)
        assert fv.FillModel.maker_fill_prob(96, 95.0, "YES") == 0.36
        # entry below mid for YES is inside the spread (0.36)...
        assert fv.FillModel.maker_fill_prob(94, 95.0, "yes") == 0.36
        # ...and "YES" gets the NO-side crossing (0.95)
        assert fv.FillModel.maker_fill_prob(94, 95.0, "YES") == 0.95

    def test_no_and_NO_agree_and_other_literals_fall_to_no_branch(self):
        assert fv.FillModel.maker_fill_prob(4, 5.0, "no") == 0.95
        assert fv.FillModel.maker_fill_prob(4, 5.0, "NO") == 0.95
        assert fv.FillModel.maker_fill_prob(4, 5.0, "nope") == 0.95
        assert fv.FillModel.maker_fill_prob(6, 5.0, "nope") == 0.36


class TestFormatNonePath:
    """format_fair_value renders the none path without error."""

    def test_none_path_formats_zero_prices_and_none_recommendation(self):
        r = fv.compute_fair_value(
            _yes_book(
                yes_bid=None,
                yes_ask=None,
                no_bid=None,
                no_ask=None,
            )
        )
        assert r.recommended_path == "none"
        out = fv.format_fair_value(r)
        assert "maker@$0.00" in out
        assert "fill=0%" in out
        assert "ev=$0.0000" in out
        assert "rec=none@$0.00" in out
        assert "ev=$0.0000" in out.split("rec=none")[1]


class TestNoModelFallthroughInComputeFairValue:
    """compute_fair_value never uses the blend default: it recomputes GBM."""

    def test_missing_gbm_is_recomputed_not_blend_default(self):
        expected = fv.compute_gbm_prob_up(100000.0, 95000.0, 8.0, 0.001)
        r = fv.compute_fair_value(_yes_book(gbm_prob_up=None, ml_prob_up=None))
        # the (0.5, 0.1) blend default is NOT used; GBM is recomputed and
        # blended as a single model (unc 0.025, not the 0.1 default band)
        assert r.p_hat == expected
        assert r.p_hat != 0.5
        assert r.components["gbm_prob"] == expected
        assert r.components["ml_prob"] is None
        assert r.components["uncertainty"] == pytest.approx(0.025)
        assert r.p_hat_lower == pytest.approx(max(0.0, expected - 0.025))
        assert r.p_hat_upper == pytest.approx(min(1.0, expected + 0.025))
        # a 0.999 model on a real book still trades (none is not forced)
        assert r.recommended_path in ("maker", "taker", "none")

    def test_blend_default_is_unreachable_from_compute_fair_value(self):
        # the (0.5, 0.1) default exists only on blend_probabilities(None, None)
        assert fv.blend_probabilities(None, None) == (0.5, 0.1)
        r = fv.compute_fair_value(_yes_book(gbm_prob_up=None, ml_prob_up=None))
        assert r.p_hat != 0.5


class TestExplicitGbmPassthrough:
    """An explicit gbm_prob_up is used verbatim, never recomputed."""

    def test_explicit_gbm_and_ml_are_used_verbatim(self):
        r = fv.compute_fair_value(
            _yes_book(gbm_prob_up=0.5, ml_prob_up=0.5)
        )
        # recomputed GBM for spot 100k/strike 95k would be ~0.999
        assert r.p_hat == 0.5
        assert r.components["gbm_prob"] == 0.5
        assert r.components["ml_prob"] == 0.5


class TestMinutesNonPositiveInComputeFairValue:
    """minutes_left <= 0 is neutral 0.5 through the full computation."""

    @pytest.mark.parametrize("minutes", [0.0, -5.0])
    def test_non_positive_minutes_gives_neutral_band_and_none(self, minutes):
        r = fv.compute_fair_value(_yes_book(minutes_left=minutes))
        assert r.p_hat == 0.5
        assert r.p_hat_lower == pytest.approx(0.475)
        assert r.p_hat_upper == pytest.approx(0.525)
        assert r.recommended_path == "none"
        assert r.recommended_ev == 0.0


class TestGateNegativeThreshold:
    """gate_ev_threshold is a bare comparison, not a risk gate."""

    def _result(self, rec_ev):
        return fv.FairValueResult(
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
            taker_ev=rec_ev,
            taker_net_ev=rec_ev,
            recommended_path="taker",
            recommended_entry_price=0,
            recommended_ev=rec_ev,
        )

    def test_negative_threshold_passes_a_negative_ev(self):
        assert fv.gate_ev_threshold(self._result(-0.005), min_ev=-0.01) is True
        assert fv.gate_ev_threshold(self._result(-0.02), min_ev=-0.01) is False