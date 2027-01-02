#!/usr/bin/env python3
"""GAP107-11: expiry_core.py - EDGE audit beyond the existing suites.

Existing coverage (NOT duplicated): tests/test_gap46_06_gap46_expiry_core_boundaries.py
(49 tests) pins the primary surface - get_expiry_min_prob window/cutoff
boundaries + interpolation + raises, _require_utc/_parse_utc valid+naive+non-
UTC, promo active/expired/exact-boundary, taker coeff promo on/off, taker fee
banker's rounding + zero-contracts/zero-price/price-one, evaluate allowed/
rejected (below-threshold, ev negative/zero, exact model threshold) +
polymarket.us telemetry + naive-now raise, config order/bounds/rebate validation,
pure fixtures, and ticks_locked edge cases.

This file fills ONLY the edges those leave open (EP/BVA/error-guessing; no
CLI/exit surface - the module is imported functions, exercised directly):

  GAP/current-behavior pins (documented, not asserted as contracts):
  1. evaluate_expiry_candidate: nan model_prob or nan fee_adjusted_net_ev are
     REJECTED (fail-closed, NaN comparisons are False) but the telemetry still
     carries the NaN; inf fee_adjusted_net_ev is ADMITTED (inf >= 0.05 is True)
     - a fail-open on infinity, pinned as observed.
  2. evaluate_expiry_candidate: nan/inf seconds_to_expiry raise ValueError that
     PROPAGATES (get_expiry_min_prob is not caught inside evaluate); -0.0
     seconds is treated as 0 and raises "blocked inside the final 15 seconds".
  3. evaluate_expiry_candidate: a non-UTC OFFSET now (e.g. +05:00) raises
     ValueError "must be UTC" (naive is covered, offset is not, through evaluate).
  4. polymarket_us_taker_fee validates NOTHING: negative contracts and prices
     outside [0, 1] yield NEGATIVE fees; fractional contracts are accepted and
     computed; nan contracts/price yield a silent NaN fee (no exception); inf
     contracts raises decimal.InvalidOperation; 1e18 contracts yields a huge
     but finite fee (no overflow).
  5. get_polymarket_us_taker_coeff at the EXACT promo expiry uses the POST-promo
     rebate (promo_active uses strict <), one microsecond before uses the promo
     rebate - the inclusive boundary is pinned.
  6. _parse_utc: empty / date-only / lowercase-z / garbage all raise ValueError;
     a SPACE separator and a missing-seconds form are ACCEPTED (fromisoformat
     leniency) and normalize to UTC.
  7. _float_env (private, config feeder) rejects non-finite values (nan/inf)
     with ValueError while accepting finite and the default when unset.

  CONTROLS (must behave as the formula/boundaries say):
  8. get_expiry_min_prob accepts a numeric string, returns MODEL_PROB_MIN for
     huge seconds, raises for -0.0 and for bool (int subclass) seconds;
     evaluate admits ev == 0.05 exactly when model_prob is above the threshold.

DRY-only: pure/mocked fixtures, no live network/keys/services, no production
source edits. ASCII-only source.
"""

from __future__ import annotations

import datetime as dt
import decimal
import math
from decimal import Decimal, ROUND_HALF_EVEN

import pytest

import expiry_core as ec

NOW = dt.datetime(2027, 1, 2, 0, 0, 0, tzinfo=dt.timezone.utc)
OFF_5 = dt.timezone(dt.timedelta(hours=5))
OFF_NOW = dt.datetime(2027, 1, 2, 0, 0, 0, tzinfo=OFF_5)


def _expected_fee(contracts, price, now):
    """Independent recomputation of the documented fee formula."""
    coeff = ec.get_polymarket_us_taker_coeff(now)
    exact = (Decimal(str(coeff)) * Decimal(str(contracts)) * Decimal(str(price))
             * (1 - Decimal(str(price))))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


# ---------------------------------------------------------------------------
# evaluate_expiry_candidate: non-finite inputs and offset-now (GAP pins)
# ---------------------------------------------------------------------------

class TestEvaluateNonFiniteAndOffset:
    def test_nan_model_prob_rejected_fail_closed(self):
        # GAP/document: nan >= threshold is False, so nan model_prob is
        # rejected (fail-closed) but telemetry still carries the NaN.
        allowed, telemetry = ec.evaluate_expiry_candidate(
            "poly", 120, float("nan"), 0.10, NOW)
        assert allowed is False
        assert math.isnan(telemetry["model_prob"])

    def test_nan_ev_rejected_fail_closed(self):
        # GAP/document: nan fee_adjusted_net_ev is rejected (fail-closed).
        allowed, telemetry = ec.evaluate_expiry_candidate(
            "poly", 120, 0.99, float("nan"), NOW)
        assert allowed is False
        assert math.isnan(telemetry["fee_adjusted_net_ev"])

    def test_inf_ev_admitted_gap(self):
        # GAP/document: inf >= 0.05 is True, so an infinite EV is ADMITTED -
        # a fail-open on infinity, pinned as observed.
        allowed, _ = ec.evaluate_expiry_candidate(
            "poly", 120, 0.99, float("inf"), NOW)
        assert allowed is True

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_seconds_raise_through_evaluate(self, bad):
        # GAP/document: the ValueError from get_expiry_min_prob propagates out
        # of evaluate (not caught) for non-finite seconds.
        with pytest.raises(ValueError, match="must be finite"):
            ec.evaluate_expiry_candidate("poly", bad, 0.99, 0.10, NOW)

    def test_negative_utc_offset_now_raises(self):
        # GAP/document: a non-UTC offset now raises "must be UTC" through
        # evaluate (naive is covered elsewhere, an offset is not).
        with pytest.raises(ValueError, match="must be UTC"):
            ec.evaluate_expiry_candidate("poly", 120, 0.99, 0.10, OFF_NOW)

    def test_ev_zero_point_zero_five_boundary_allowed(self):
        # CONTROL: ev == 0.05 exactly is admitted (inclusive >=) when model_prob
        # is above the threshold; use seconds > window start so the threshold
        # is MODEL_PROB_MIN and 0.99 is safely above it.
        allowed, _ = ec.evaluate_expiry_candidate(
            "poly", 120, 0.99, 0.05, NOW)
        assert allowed is True


# ---------------------------------------------------------------------------
# get_expiry_min_prob: leniency and bool/-0.0 edges (GAP/controls)
# ---------------------------------------------------------------------------

class TestGetExpiryMinProbLeniencyEdges:
    def test_numeric_string_accepted(self):
        # CONTROL: a numeric string is coerced by float() and matches the
        # numeric result.
        assert ec.get_expiry_min_prob("30") == ec.get_expiry_min_prob(30)

    def test_huge_seconds_returns_model_min(self):
        # CONTROL/BVA: huge seconds is above the window start -> MODEL_PROB_MIN.
        assert ec.get_expiry_min_prob(1e308) == ec.MODEL_PROB_MIN

    @pytest.mark.parametrize("bad", [-0.0, True, False])
    def test_bool_and_negative_zero_seconds_raise(self, bad):
        # GAP/error-guessing: bool is an int subclass so True/False are treated
        # as 1/0 seconds (inside the cutoff -> raise); -0.0 is 0 -> raises.
        with pytest.raises(ValueError, match="blocked inside the final 15"):
            ec.get_expiry_min_prob(bad)


# ---------------------------------------------------------------------------
# polymarket_us_taker_fee: unvalidated inputs (GAP pins)
# ---------------------------------------------------------------------------

class TestTakerFeeUnvalidatedInputs:
    def test_negative_contracts_yield_negative_fee(self):
        # GAP/no validation: negative contracts produce a NEGATIVE fee (the
        # formula is linear in contracts and nothing rejects it).
        fee = ec.polymarket_us_taker_fee(-5, 0.5, NOW)
        assert fee < 0
        assert fee == _expected_fee(-5, 0.5, NOW)

    @pytest.mark.parametrize("price", [1.5, -0.5])
    def test_price_outside_unit_range_yields_negative_fee(self, price):
        # GAP/no validation: price outside [0, 1] gives (1-price) with the
        # wrong sign -> negative fee, unvalidated.
        fee = ec.polymarket_us_taker_fee(5, price, NOW)
        assert fee < 0
        assert fee == _expected_fee(5, price, NOW)

    def test_fractional_contracts_accepted(self):
        # GAP/leniency: fractional contracts are accepted and computed (no
        # integer validation), matching the formula.
        fee = ec.polymarket_us_taker_fee(0.5, 0.5, NOW)
        assert isinstance(fee, float)
        assert fee == _expected_fee(0.5, 0.5, NOW)

    @pytest.mark.parametrize(
        "contracts,price",
        [(float("nan"), 0.5), (5, float("nan"))],
    )
    def test_nan_contracts_or_price_yield_nan_fee(self, contracts, price):
        # GAP/no validation: NaN inputs yield a NaN fee silently (no raise).
        fee = ec.polymarket_us_taker_fee(contracts, price, NOW)
        assert math.isnan(fee)

    def test_inf_contracts_raises_invalid_operation(self):
        # GAP/exception path: inf contracts make Decimal quantize raise
        # decimal.InvalidOperation (propagates, not converted to a fee).
        with pytest.raises(decimal.InvalidOperation):
            ec.polymarket_us_taker_fee(float("inf"), 0.5, NOW)

    def test_huge_contracts_finite(self):
        # GAP/BVA: 1e18 contracts yield a huge but FINITE fee (no overflow to
        # inf; Decimal handles the magnitude and the cents quantize holds).
        fee = ec.polymarket_us_taker_fee(10 ** 18, 0.5, NOW)
        assert math.isfinite(fee)
        assert fee > 0
        assert fee == _expected_fee(10 ** 18, 0.5, NOW)


# ---------------------------------------------------------------------------
# get_polymarket_us_taker_coeff: promo boundary semantics (inclusive <)
# ---------------------------------------------------------------------------

class TestTakerCoeffPromoBoundary:
    def test_coeff_at_exact_promo_expiry_uses_post_promo_rebate(self):
        # CONTROL/boundary: promo_active uses strict <, so AT the exact expiry
        # the promo is inactive -> post-promo rebate (not the promo rebate).
        at_expiry = ec.get_polymarket_us_taker_coeff(
            ec.POLYMARKET_US_PROMO_EXPIRES_AT)
        expected = (ec.POLYMARKET_US_TAKER_BASE_COEFF
                    * (1.0 - ec.POLYMARKET_US_POST_PROMO_REBATE))
        assert at_expiry == expected

    def test_coeff_one_microsecond_before_uses_promo_rebate(self):
        # CONTROL/boundary: one microsecond before expiry the promo IS active
        # -> promo rebate (distinct from the exact-expiry coefficient).
        before = ec.get_polymarket_us_taker_coeff(
            ec.POLYMARKET_US_PROMO_EXPIRES_AT - dt.timedelta(microseconds=1))
        expected = (ec.POLYMARKET_US_TAKER_BASE_COEFF
                    * (1.0 - ec.POLYMARKET_US_PROMO_TAKER_REBATE))
        assert before == expected


# ---------------------------------------------------------------------------
# _parse_utc: malformed raises vs lenient accepted forms
# ---------------------------------------------------------------------------

class TestParseUtcMalformedAndLenient:
    def test_parse_utc_empty_raises(self):
        # GAP/malformed: empty string raises ValueError (Invalid isoformat).
        with pytest.raises(ValueError):
            ec._parse_utc("X", "")

    def test_parse_utc_date_only_raises(self):
        # GAP/malformed: a date-only string parses naive then raises
        # "must be timezone-aware UTC".
        with pytest.raises(ValueError, match="timezone-aware UTC"):
            ec._parse_utc("X", "2026-12-30")

    def test_parse_utc_lowercase_z_raises(self):
        # GAP/malformed: only uppercase "Z" is replaced, so a lowercase "z"
        # is invalid isoformat -> raises.
        with pytest.raises(ValueError):
            ec._parse_utc("X", "2026-12-30T00:00:00z")

    def test_parse_utc_garbage_raises(self):
        # GAP/malformed: non-date text raises ValueError.
        with pytest.raises(ValueError):
            ec._parse_utc("X", "not-a-date")

    def test_parse_utc_space_separator_accepted(self):
        # CONTROL/leniency: a space separator is accepted by fromisoformat and
        # normalizes to UTC.
        parsed = ec._parse_utc("X", "2026-12-30 00:00:00Z")
        assert parsed == dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc)

    def test_parse_utc_no_seconds_accepted(self):
        # CONTROL/leniency: a missing-seconds form is accepted and normalizes
        # to UTC.
        parsed = ec._parse_utc("X", "2026-12-30T00:00Z")
        assert parsed == dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------------------
# _float_env: non-finite rejection (config feeder, private but directly testable)
# ---------------------------------------------------------------------------

class TestFloatEnvNonFinite:
    @pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
    def test_float_env_rejects_non_finite(self, monkeypatch, bad):
        # GAP/config: _float_env raises ValueError for non-finite values
        # (nan/inf) instead of silently accepting them.
        monkeypatch.setenv("GAP107_FLOAT_ENV_TEST", bad)
        with pytest.raises(ValueError, match="must be finite"):
            ec._float_env("GAP107_FLOAT_ENV_TEST", 1.0)

    def test_float_env_accepts_finite_and_default(self, monkeypatch):
        # CONTROL: finite values parse and an unset var yields the default.
        monkeypatch.setenv("GAP107_FLOAT_ENV_TEST", "1.5")
        assert ec._float_env("GAP107_FLOAT_ENV_TEST", 1.0) == 1.5
        monkeypatch.delenv("GAP107_FLOAT_ENV_TEST")
        assert ec._float_env("GAP107_FLOAT_ENV_TEST", 2.5) == 2.5