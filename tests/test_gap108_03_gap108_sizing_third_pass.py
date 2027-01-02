#!/usr/bin/env python3
"""GAP108-03: DRY-only third-pass edge audit of sizing.py.

Existing suites already pin the broad sizing behavior (test_gap101_07,
test_gap102_08, test_gap104_07, test_gap105_06, test_gap10_10, test_gap41_02,
test_gap44_11, test_position_sizing, test_contract_granularity,
test_gap100_06 and the test_shared_exposure* files). This file adds only the
edges those leave open: non-finite and boolean inputs, exact epsilon/boundary
values, and type laxness.

Filled gaps (each test names the edge):
  * calculate_kelly_fraction: +inf/-inf/nan win_prob, nan/inf/-1 entry price,
    bool entry accepted as 1 cent (no type validation).
  * calculate_net_ev: nan/+inf win_prob propagate, nan entry propagates,
    inf entry -> -inf, aggressive_fill None is the maker path (== False).
  * calculate_market_impact: negative impact_coefficient is not validated and
    yields negative impact; nan size; nan/inf entry -> 0.0; inf depth -> 0.0;
    negative size/depth -> 0.0.
  * drawdown_safe_cap_dollars: nan/inf bankrolls propagate, bool True/False
    (1/0 dollars), exact 25.0 threshold switches branches, and the 0.02
    micro-bootstrap cutoff (0.019 -> full, 0.02 -> rounded half).
  * contract_granularity_block: the 1e-9 affordability tolerance (one-1e-9
    passes, one-2e-9 blocks), bool entry accepted as 1 cent, nan/100/0 -> None.
  * _usable_venue_snapshot: string cash coerced with float(); max_age 0 exact
    boundary usable and +1s stale; max_age nan is fail-open (usable) and
    negative is stale; exposures None/list -> None.
  * shared_exposure_cap_dollars: bool new/pct/now/max_age -> 0.0 (booleans are
    rejected even where True == 1), pct > 1 -> 0.0, reservation status
    whitespace/case normalized, bool confirmed_at/dollars fail closed.
  * _derive_asset: non-str series/ticker raise AttributeError (no validation);
    mixed-case "KXbtc15M" returns the raw lowercase "btc" (KX branch does not
    uppercase), lowercase "KXbtc15m" is not recognized, plain "btc" normalized.
  * _recent_volatility: nan/inf/negative entry clamp to the 0.5 ceiling, bool
    True (1 cent) gives 0.49.
  * volatility_adjusted_kelly_fraction: +inf win_prob caps at 1.0, nan -> 0.0.
  * kelly_fraction_for_regime: negative fractions are not clamped; a non-str
    or empty regime falls back to the unknown multiplier.

These are pins of current behavior, not production changes: no sizing code is
modified, and no live order, network call, key or service is touched.
"""

import math

import pytest

from fees import buy_cash_out
from sizing import (
    ExposureReservation,
    VenueExposureSnapshot,
    _derive_asset,
    _recent_volatility,
    _usable_venue_snapshot,
    calculate_kelly_fraction,
    calculate_market_impact,
    calculate_net_ev,
    contract_granularity_block,
    drawdown_safe_cap_dollars,
    kelly_fraction_for_regime,
    shared_exposure_cap_dollars,
    volatility_adjusted_kelly_fraction,
)


def _snapshot(**kwargs):
    base = {
        "venue": "kalshi",
        "mode": "dry",
        "source_ts": 1000.0,
        "cash": 100.0,
        "exposure": 0.0,
        "exposures": {"BTC": 0.0},
    }
    base.update(kwargs)
    return VenueExposureSnapshot(**base)


def _snaps():
    return {"kalshi": _snapshot(source_ts=1000.0, cash=1000.0, exposure=100.0,
                               exposures={"BTC": 100.0})}


class TestKellyNonFiniteEdges:
    def test_positive_infinite_win_prob_returns_infinite(self):
        result = calculate_kelly_fraction(float("inf"), 50)
        assert math.isinf(result)
        assert result > 0

    def test_negative_infinite_win_prob_clips_to_zero(self):
        assert calculate_kelly_fraction(float("-inf"), 50) == 0.0

    def test_nan_win_prob_clips_to_zero(self):
        assert calculate_kelly_fraction(float("nan"), 50) == 0.0

    def test_nan_entry_price_returns_zero(self):
        assert calculate_kelly_fraction(0.6, float("nan")) == 0.0

    def test_infinite_entry_price_returns_zero(self):
        assert calculate_kelly_fraction(0.6, float("inf")) == 0.0

    def test_negative_entry_price_returns_zero(self):
        assert calculate_kelly_fraction(0.6, -1) == 0.0

    def test_bool_entry_price_is_accepted_as_one_cent(self):
        # bool is an int subclass; True == 1 cent and there is no type check.
        assert calculate_kelly_fraction(0.6, True) == pytest.approx(
            0.5959595959595959)


class TestNetEvNonFiniteEdges:
    def test_nan_win_prob_propagates_nan(self):
        assert math.isnan(calculate_net_ev(float("nan"), 50))

    def test_positive_infinite_win_prob_propagates_infinite(self):
        result = calculate_net_ev(float("inf"), 50)
        assert math.isinf(result)
        assert result > 0

    def test_nan_entry_price_propagates_nan(self):
        assert math.isnan(calculate_net_ev(0.6, float("nan")))

    def test_infinite_entry_price_returns_negative_infinite(self):
        assert calculate_net_ev(0.6, float("inf")) == -float("inf")

    def test_aggressive_fill_none_equals_false_maker_path(self):
        assert calculate_net_ev(0.6, 50, aggressive_fill=None) == pytest.approx(
            calculate_net_ev(0.6, 50, aggressive_fill=False))


class TestMarketImpactNonFiniteEdges:
    def test_negative_impact_coefficient_is_not_validated(self):
        # measured -0.2 for $100 size / 100 depth / 50c at -0.001 per unit
        assert calculate_market_impact(100.0, 100.0, 50, -0.001) == pytest.approx(
            -0.2)

    def test_nan_size_propagates_nan(self):
        assert math.isnan(
            calculate_market_impact(float("nan"), 100.0, 50, 0.001))

    def test_nan_entry_price_returns_zero(self):
        assert calculate_market_impact(
            100.0, 100.0, float("nan"), 0.001) == 0.0

    def test_infinite_entry_price_returns_zero(self):
        assert calculate_market_impact(
            100.0, 100.0, float("inf"), 0.001) == 0.0

    def test_infinite_depth_returns_zero(self):
        assert calculate_market_impact(
            100.0, float("inf"), 50, 0.001) == 0.0

    def test_negative_size_returns_zero(self):
        assert calculate_market_impact(-100.0, 100.0, 50, 0.001) == 0.0

    def test_negative_depth_returns_zero(self):
        assert calculate_market_impact(100.0, -100.0, 50, 0.001) == 0.0


class TestDrawdownNonFiniteEdges:
    def test_nan_bankroll_propagates_nan(self):
        assert math.isnan(drawdown_safe_cap_dollars(float("nan")))

    def test_infinite_bankroll_propagates_infinite(self):
        assert math.isinf(drawdown_safe_cap_dollars(float("inf")))

    def test_bool_true_is_one_dollar_bootstrap(self):
        # True == 1.0, below the 25.0 threshold and >= 0.02 -> 0.5
        assert drawdown_safe_cap_dollars(True) == pytest.approx(0.5)

    def test_bool_false_is_zero(self):
        assert drawdown_safe_cap_dollars(False) == 0.0

    def test_exact_threshold_uses_per_trade_branch(self):
        assert drawdown_safe_cap_dollars(25.0) == pytest.approx(12.5)

    def test_just_below_threshold_uses_bootstrap_branch(self):
        assert drawdown_safe_cap_dollars(24.999) == pytest.approx(12.4995)

    def test_micro_bootstrap_two_cent_cutoff(self):
        assert drawdown_safe_cap_dollars(0.019) == pytest.approx(0.019)
        assert drawdown_safe_cap_dollars(0.02) == pytest.approx(0.01)


class TestGranularityEpsilonAndTypes:
    def test_one_contract_minus_one_e_minus_9_fits(self):
        one = buy_cash_out(1.0, 0.5, taker=False, series="KXBTC15M")
        assert contract_granularity_block(
            1000.0, 50, cap_dollars=one - 1e-9) is None

    def test_one_contract_minus_two_e_minus_9_blocks(self):
        one = buy_cash_out(1.0, 0.5, taker=False, series="KXBTC15M")
        block = contract_granularity_block(
            1000.0, 50, cap_dollars=one - 2e-9)
        assert block is not None
        assert "1.0x short" in block["reason"]

    def test_bool_entry_price_is_accepted_as_one_cent(self):
        # True == 1 cent; a $1000 bankroll's cap easily buys it.
        assert contract_granularity_block(1000.0, True) is None

    @pytest.mark.parametrize("price", [float("nan"), 100, 0])
    def test_nonpositive_or_full_price_returns_none(self, price):
        assert contract_granularity_block(1000.0, price) is None


class TestUsableSnapshotEdges:
    def test_string_cash_is_coerced_with_float(self):
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(cash="100.0")},
            "kalshi", "dry", "BTC", 1000, 5) == (1000.0, 100.0, 0.0, 0.0)

    def test_max_age_zero_exact_timestamp_is_usable(self):
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(source_ts=1000.0)},
            "kalshi", "dry", "BTC", 1000, 0) == (1000.0, 100.0, 0.0, 0.0)

    def test_max_age_zero_one_second_old_is_stale(self):
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(source_ts=999.0)},
            "kalshi", "dry", "BTC", 1000, 0) is None

    def test_nan_max_age_is_fail_open_and_usable(self):
        # the helper itself does not finite-check max_age; the shared-cap
        # wrapper rejects nan before calling it.
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(source_ts=999.0)},
            "kalshi", "dry", "BTC", 1000, float("nan")) == (
                999.0, 100.0, 0.0, 0.0)

    def test_negative_max_age_is_stale(self):
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(source_ts=999.0)},
            "kalshi", "dry", "BTC", 1000, -1) is None

    def test_exposures_none_or_non_mapping_is_unusable(self):
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(exposures=None)},
            "kalshi", "dry", "BTC", 1000, 5) is None
        assert _usable_venue_snapshot(
            {"kalshi": _snapshot(exposures=[1, 2])},
            "kalshi", "dry", "BTC", 1000, 5) is None


class TestSharedCapBoolAndReservationEdges:
    def test_boolean_new_pct_now_and_max_age_fail_closed(self):
        snaps = _snaps()
        assert shared_exposure_cap_dollars(
            "BTC", True, snaps, mode="dry",
            correlated_cap_pct=0.2, now=1000) == 0.0
        assert shared_exposure_cap_dollars(
            "BTC", 100.0, snaps, mode="dry",
            correlated_cap_pct=True, now=1000) == 0.0
        assert shared_exposure_cap_dollars(
            "BTC", 100.0, snaps, mode="dry",
            correlated_cap_pct=0.2, now=True) == 0.0
        assert shared_exposure_cap_dollars(
            "BTC", 100.0, snaps, mode="dry",
            correlated_cap_pct=0.2, now=1000,
            max_snapshot_age_seconds=True) == 0.0

    def test_cap_pct_above_one_fails_closed(self):
        assert shared_exposure_cap_dollars(
            "BTC", 100.0, _snaps(), mode="dry",
            correlated_cap_pct=1.5, now=1000) == 0.0

    def test_reservation_status_whitespace_and_case_normalized(self):
        # pending " PENDING " counts, leaving exactly $50 of the $200 cap
        assert shared_exposure_cap_dollars(
            "BTC", 50.0, _snaps(),
            [ExposureReservation("kalshi", "dry", "BTC", 50.0,
                                 " PENDING ", 1000.5)],
            mode="dry", correlated_cap_pct=0.2, now=1000) == pytest.approx(50.0)

    def test_boolean_confirmed_at_or_dollars_fail_closed(self):
        snaps = _snaps()
        assert shared_exposure_cap_dollars(
            "BTC", 100.0, snaps,
            [ExposureReservation("kalshi", "dry", "BTC", 50.0,
                                 "confirmed", True)],
            mode="dry", correlated_cap_pct=0.2, now=1000) == 0.0
        # if True were accepted as $1 the remaining $99 would fit $99
        assert shared_exposure_cap_dollars(
            "BTC", 99.0, snaps,
            [ExposureReservation("kalshi", "dry", "BTC", True,
                                 "pending", 1000.5)],
            mode="dry", correlated_cap_pct=0.2, now=1000) == 0.0


class TestDeriveAssetTypeAndCaseEdges:
    def test_non_string_series_or_ticker_raises_attribute_error(self):
        with pytest.raises(AttributeError):
            _derive_asset(123, "")
        with pytest.raises(AttributeError):
            _derive_asset("", 123)

    def test_mixed_case_kx_series_returns_raw_token_without_uppercasing(self):
        # the KX branch returns s[2:-3] as-is; only the plain-asset path uppercases
        assert _derive_asset("KXbtc15M", "") == "btc"

    def test_lowercase_kx_series_is_not_recognized(self):
        assert _derive_asset("KXbtc15m", "") == ""

    def test_plain_lowercase_asset_is_normalized(self):
        assert _derive_asset("btc", "") == "BTC"


class TestVolatilityEdges:
    @pytest.mark.parametrize("entry,expected", [
        (-1, 0.5),
        (float("nan"), 0.5),
        (float("inf"), 0.5),
        (True, 0.49),
    ])
    def test_nonfinite_negative_or_bool_entry_clamps(self, entry, expected):
        assert _recent_volatility(entry, 0.6) == pytest.approx(expected)


class TestVolatilityAdjustedNonFinite:
    def test_positive_infinite_win_prob_caps_at_one(self):
        assert volatility_adjusted_kelly_fraction(
            float("inf"), 50) == pytest.approx(1.0)

    def test_nan_win_prob_returns_zero(self):
        assert volatility_adjusted_kelly_fraction(
            float("nan"), 50) == 0.0


class TestKellyFractionForRegimeEdges:
    def test_negative_fraction_is_not_clamped(self):
        assert kelly_fraction_for_regime(-0.1, "trending") == pytest.approx(-0.1)

    @pytest.mark.parametrize("regime", [123, ""])
    def test_non_string_or_empty_regime_uses_unknown_multiplier(self, regime):
        assert kelly_fraction_for_regime(0.25, regime) == pytest.approx(0.25)
