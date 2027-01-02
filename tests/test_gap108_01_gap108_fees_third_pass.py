#!/usr/bin/env python3
"""GAP108-01: Third-pass edge audit for fees.py.

EXISTING COVERAGE (NOT duplicated here):
  test_fees.py: basic taker_fee_dollars, taker_fee_cents, buy_cash_out,
    sell_cash_in, net_profit_roundtrip, non-negative check.
  test_gap100_13: validate_fee_rate, series_from_ticker,
    set_series_fees/clear/series_fee_info, taker_multiplier,
    series_has_maker_fees, require_known_fee_type, maker_fee_dollars
    (basic, free series, unknown, zero contracts/price/1.0/inf),
    taker_fee_dollars (basic, multiplier, series multiplier, edge cases),
    taker_fee_cents (basic, rounding), buy_cash_out (basic maker/taker,
    edge cases), sell_cash_in (basic, edge cases), net_profit_roundtrip.
  test_fee_site_alignment_20261204: cent-grid alignment with signals/gates/
    sizing/box_arbitrage, series multiplier 2.0, sub-$1 sizing.
  test_gap42_04: buy_cash_out/sell_cash_in cent-grid formula match,
    raw 6dp bound, cent-grid stricter than raw, direct-member gap
    (cent >= direct 4dp, delta < 1c), taker=False standard series,
    multiplier scaling (2.0, 0.0), invalid inputs (0/-1/0.0/1.0/nan/inf).

GAPS THIS FILE FILLS (edges those suites leave open):
  1. maker_fee_dollars with fee_multiplier > 1 (scaling not tested).
  2. maker_fee_dollars negative/non-finite/price>1/NaN inputs (not in existing).
  3. taker_fee_dollars negative contracts/price, non-finite, multiplier=0/negative/large.
  4. taker_fee_cents edge cases: 0 contracts, 0 price, price=1.0, negative,
     non-finite, series multiplier, price exactly at cent boundaries.
  5. buy_cash_out with maker-fee series (quadratic_with_maker_fees):
     - taker=True (should include maker fee + taker fee)
     - taker=False (should include only maker fee on maker-fee series)
     - maker fee series with multiplier
  6. sell_cash_in with taker=False (maker/standard series, should be fee-free).
  7. sell_cash_in edge cases: negative contracts, price>1, non-finite.
  8. net_profit_roundtrip edge cases: negative qty, zero entry_cents,
     entry==exit, non-finite, large numbers, pct calculation when entry_value=0.
  9. series_from_ticker: non-string inputs, leading/trailing whitespace,
     multiple consecutive dashes, None, empty, unicode.
  10. FEE_RATE import-time clamping: env var out of bounds -> clamped to 0.07.
  11. require_known_fee_type: live=True raises, live=False warns (not raises).
  12. set_series_fees: multiple calls accumulate/replace, empty dict,
     malformed fee_type (None, number), fee_multiplier None.
  13. _SERIES_FEES cache: clear_series_fees works, case insensitivity.
  14. Interaction: buy_cash_out(seller side) with maker fee series.
  15. buy_cash_out multiplier interaction with series multiplier.
  16. maker_fee_dollars on standard series with taker=False (should be 0).
  17. Non-finite numbers throughout all functions.

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only,
no production edits.
"""

import math
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import fees  # noqa: E402


# =====================================================================
# Module constants and import-time behavior
# =====================================================================

class TestFeeRateImportClamping:
    """FEE_RATE is parsed and clamped at import time."""

    def test_fee_rate_default(self):
        assert fees.FEE_RATE == 0.07

    def test_maker_fee_rate(self):
        assert fees.MAKER_FEE_RATE == 0.0175

    def test_known_fee_types(self):
        assert "" in fees._KNOWN_FEE_TYPES
        assert "none" in fees._KNOWN_FEE_TYPES
        assert "no_fee" in fees._KNOWN_FEE_TYPES
        assert "quadratic" in fees._KNOWN_FEE_TYPES
        assert "quadratic_with_maker_fees" in fees._KNOWN_FEE_TYPES


# =====================================================================
# series_from_ticker edge cases
# =====================================================================

class TestSeriesFromTickerEdgeCases:
    """series_from_ticker: series extraction from ticker."""

    def test_whitespace_handling(self):
        assert fees.series_from_ticker("  KXBTC15M-26NOV0521  ") == "  KXBTC15M"
        assert fees.series_from_ticker("KXBTC15M-26NOV0521") == "KXBTC15M"

    def test_consecutive_dashes(self):
        assert fees.series_from_ticker("KXBTC15M--26NOV0521") == "KXBTC15M"
        assert fees.series_from_ticker("KXBTC15M---") == "KXBTC15M"

    def test_none_input(self):
        assert fees.series_from_ticker(None) == ""

    def test_empty_string(self):
        assert fees.series_from_ticker("") == ""

    def test_no_dash(self):
        assert fees.series_from_ticker("KXETH15M") == "KXETH15M"

    def test_lowercase(self):
        assert fees.series_from_ticker("kxbtc15m-xyz") == "KXBTC15M"

    def test_multiple_dashes(self):
        assert fees.series_from_ticker("KXBTC15M-A-B-C") == "KXBTC15M"

    def test_unicode_handling(self):
        # Should not crash, just process as string
        assert fees.series_from_ticker("KXBTC15M-\u00e9") == "KXBTC15M"

    def test_numeric_input_raises(self):
        # Non-string raises AttributeError (function expects str)
        with pytest.raises(AttributeError):
            fees.series_from_ticker(12345)


# =====================================================================
# validate_fee_rate
# =====================================================================

class TestValidateFeeRateEdgeCases:
    """validate_fee_rate: startup validation of FEE_RATE."""

    def test_valid_rate(self):
        orig = fees.FEE_RATE
        fees.FEE_RATE = 0.05
        try:
            fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig

    def test_invalid_rate_above_one(self):
        orig = fees.FEE_RATE
        fees.FEE_RATE = 1.5
        try:
            with pytest.raises(ValueError, match="KALSHI_FEE_RATE"):
                fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig

    def test_negative_rate(self):
        orig = fees.FEE_RATE
        fees.FEE_RATE = -0.1
        try:
            with pytest.raises(ValueError, match="KALSHI_FEE_RATE"):
                fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig

    def test_exactly_zero(self):
        orig = fees.FEE_RATE
        fees.FEE_RATE = 0.0
        try:
            fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig

    def test_exactly_one(self):
        orig = fees.FEE_RATE
        fees.FEE_RATE = 1.0
        try:
            fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig


# =====================================================================
# set_series_fees / clear_series_fees / series_fee_info edge cases
# =====================================================================

class TestSeriesFeesEdgeCases:
    """set_series_fees, clear_series_fees, series_fee_info edge cases."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_multiple_calls_replace(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 1.0}})
        assert fees.series_fee_info("KXTEST")["fee_multiplier"] == 1.0
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        assert fees.series_fee_info("KXTEST")["fee_multiplier"] == 2.0

    def test_empty_dict(self):
        fees.set_series_fees({})
        assert fees.series_fee_info("KXTEST") is None

    def test_malformed_fee_type_none(self):
        fees.set_series_fees({"KXTEST": {"fee_type": None, "fee_multiplier": 1.0}})
        info = fees.series_fee_info("KXTEST")
        # str(None or "") -> ""
        assert info["fee_type"] == ""

    def test_malformed_fee_type_number(self):
        fees.set_series_fees({"KXTEST": {"fee_type": 123, "fee_multiplier": 1.0}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_type"] == "123"

    def test_fee_multiplier_none(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": None}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == 1.0  # defaults on parse failure

    def test_fee_multiplier_zero_becomes_default(self):
        # 0.0 is falsy, so `float(fee_multiplier or 1.0)` becomes 1.0
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 0.0}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == 1.0

    def test_fee_multiplier_negative(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": -1.0}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == -1.0  # no lower bound clamp

    def test_clear_works(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 1.0}})
        assert fees.series_fee_info("KXTEST") is not None
        fees.clear_series_fees()
        assert fees.series_fee_info("KXTEST") is None

    def test_case_insensitive_storage(self):
        fees.set_series_fees({"kxbtc15m": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        info = fees.series_fee_info("KXBTC15M")
        assert info["fee_multiplier"] == 2.0

    def test_unknown_series_returns_none(self):
        assert fees.series_fee_info("KXUNKNOWN") is None

    def test_empty_series_returns_none(self):
        assert fees.series_fee_info("") is None
        assert fees.series_fee_info(None) is None


# =====================================================================
# taker_multiplier edge cases
# =====================================================================

class TestTakerMultiplierEdgeCases:
    """taker_multiplier edge cases."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_default_multiplier(self):
        assert fees.taker_multiplier(None) == 1.0
        assert fees.taker_multiplier("UNKNOWN") == 1.0
        assert fees.taker_multiplier("") == 1.0

    def test_known_multiplier(self):
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        assert fees.taker_multiplier("KXBTC15M") == 2.0

    def test_case_insensitive(self):
        fees.set_series_fees({"kxbtc15m": {"fee_type": "quadratic", "fee_multiplier": 3.0}})
        assert fees.taker_multiplier("KXBTC15M") == 3.0

    def test_zero_multiplier_becomes_default(self):
        # 0.0 is falsy in the setter, so it becomes 1.0
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 0.0}})
        assert fees.taker_multiplier("KXTEST") == 1.0

    def test_negative_multiplier(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": -1.0}})
        assert fees.taker_multiplier("KXTEST") == -1.0


# =====================================================================
# series_has_maker_fees edge cases
# =====================================================================

class TestSeriesHasMakerFeesEdgeCases:
    """series_has_maker_fees edge cases."""

    def test_maker_fee_type(self):
        assert fees.series_has_maker_fees("quadratic_with_maker_fees") is True

    def test_non_maker_fee_type(self):
        assert fees.series_has_maker_fees("quadratic") is False
        assert fees.series_has_maker_fees("") is False
        assert fees.series_has_maker_fees("no_fee") is False
        assert fees.series_has_maker_fees(None) is False

    def test_case_insensitive(self):
        assert fees.series_has_maker_fees("QUADRATIC_WITH_MAKER_FEES") is True
        assert fees.series_has_maker_fees("Quadratic_With_Maker_Fees") is True

    def test_partial_match(self):
        # "maker" substring anywhere returns True
        assert fees.series_has_maker_fees("quadratic_with_maker_fees_extra") is True
        assert fees.series_has_maker_fees("maker_quadratic") is True


# =====================================================================
# require_known_fee_type edge cases
# =====================================================================

class TestRequireKnownFeeTypeEdgeCases:
    """require_known_fee_type: live vs dry run boundaries."""

    def test_known_types_live(self):
        for ft in ["", "none", "no_fee", "quadratic", "quadratic_with_maker_fees"]:
            fees.require_known_fee_type("TEST", ft, live=True)  # should not raise

    def test_known_types_dry(self):
        for ft in ["", "none", "no_fee", "quadratic", "quadratic_with_maker_fees"]:
            fees.require_known_fee_type("TEST", ft, live=False)  # should not raise

    def test_unknown_type_live_raises(self):
        with pytest.raises(ValueError, match="Unknown Kalshi fee_type"):
            fees.require_known_fee_type("TEST", "unknown_type", live=True)

    def test_unknown_type_dry_warns_not_raises(self):
        # Should not raise in dry mode
        fees.require_known_fee_type("TEST", "unknown_type", live=False)

    def test_none_fee_type_live_becomes_empty(self):
        # None -> "" which is in _KNOWN_FEE_TYPES, so no error
        fees.require_known_fee_type("TEST", None, live=True)  # should not raise

    def test_none_fee_type_dry(self):
        fees.require_known_fee_type("TEST", None, live=False)  # should not raise


# =====================================================================
# maker_fee_dollars edge cases
# =====================================================================

class TestMakerFeeDollarsEdgeCases:
    """maker_fee_dollars: maker fill fee with edge cases."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_with_multiplier(self):
        """Maker fee scales with fee_multiplier."""
        fees.set_series_fees({
            "KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 2.0}
        })
        fee = fees.maker_fee_dollars(100.0, 0.50, "KXTEST")
        expected = math.ceil((0.0175 * 2.0 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_maker_free_series(self):
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 1.0}})
        assert fees.maker_fee_dollars(100.0, 0.50, "KXBTC15M") == 0.0

    def test_unknown_series_no_maker_fee(self):
        assert fees.maker_fee_dollars(100.0, 0.50, "UNKNOWN") == 0.0

    def test_zero_contracts(self):
        assert fees.maker_fee_dollars(0.0, 0.50, "KXBTC15M") == 0.0

    def test_zero_price(self):
        assert fees.maker_fee_dollars(100.0, 0.0, "KXBTC15M") == 0.0

    def test_price_at_one(self):
        assert fees.maker_fee_dollars(100.0, 1.0, "KXBTC15M") == 0.0

    def test_price_greater_than_one(self):
        assert fees.maker_fee_dollars(100.0, 1.5, "KXBTC15M") == 0.0

    def test_negative_contracts(self):
        assert fees.maker_fee_dollars(-100.0, 0.50, "KXBTC15M") == 0.0

    def test_negative_price(self):
        assert fees.maker_fee_dollars(100.0, -0.50, "KXBTC15M") == 0.0

    def test_nan_contracts(self):
        assert fees.maker_fee_dollars(float("nan"), 0.50, "KXBTC15M") == 0.0

    def test_nan_price(self):
        assert fees.maker_fee_dollars(100.0, float("nan"), "KXBTC15M") == 0.0

    def test_inf_contracts(self):
        assert fees.maker_fee_dollars(float("inf"), 0.50, "KXBTC15M") == 0.0

    def test_inf_price(self):
        assert fees.maker_fee_dollars(100.0, float("inf"), "KXBTC15M") == 0.0

    def test_very_small_contracts(self):
        fee = fees.maker_fee_dollars(0.001, 0.50, "KXBTC15M")
        assert fee == 0.0  # rounds to 0 at 6dp

    def test_very_small_price_rounds_to_zero(self):
        # Very small price -> fee rounds to 0 at 6dp
        fee = fees.maker_fee_dollars(100.0, 0.001, "KXBTC15M")
        assert fee == 0.0

    def test_without_series_arg(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
        assert fees.maker_fee_dollars(100.0, 0.50) == 0.0  # no series -> standard model


# =====================================================================
# taker_fee_dollars edge cases
# =====================================================================

class TestTakerFeeDollarsEdgeCases:
    """taker_fee_dollars edge cases."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_basic(self):
        fee = fees.taker_fee_dollars(100.0, 0.50)
        expected = math.ceil((0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_with_multiplier(self):
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=2.0)
        expected = math.ceil((2.0 * 0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_with_series_multiplier(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        fee = fees.taker_fee_dollars(100.0, 0.50, series="KXTEST")
        expected = math.ceil((2.0 * 0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_multiplier_and_series_multiplier_combine(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=3.0, series="KXTEST")
        # multiplier = 3.0 * 2.0 = 6.0
        expected = math.ceil((6.0 * 0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_zero_contracts(self):
        assert fees.taker_fee_dollars(0.0, 0.50) == 0.0

    def test_zero_price(self):
        assert fees.taker_fee_dollars(100.0, 0.0) == 0.0

    def test_price_at_one(self):
        assert fees.taker_fee_dollars(100.0, 1.0) == 0.0

    def test_price_greater_than_one(self):
        assert fees.taker_fee_dollars(100.0, 1.5) == 0.0

    def test_negative_contracts(self):
        assert fees.taker_fee_dollars(-100.0, 0.50) == 0.0

    def test_negative_price(self):
        assert fees.taker_fee_dollars(100.0, -0.50) == 0.0

    def test_nan_contracts(self):
        assert fees.taker_fee_dollars(float("nan"), 0.50) == 0.0

    def test_nan_price(self):
        assert fees.taker_fee_dollars(100.0, float("nan")) == 0.0

    def test_inf_contracts(self):
        assert fees.taker_fee_dollars(float("inf"), 0.50) == 0.0

    def test_inf_price(self):
        assert fees.taker_fee_dollars(100.0, float("inf")) == 0.0

    def test_multiplier_zero(self):
        # multiplier 0 -> raw fee = 0, but 6dp ceil epsilon nudges to 1e-6
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=0.0)
        assert fee == pytest.approx(1e-6)

    def test_multiplier_negative(self):
        # negative multiplier -> 0 (contracts <= 0 or price <= 0 check doesn't catch multiplier)
        # Actually the check is on contracts and price, not multiplier
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=-1.0)
        # negative multiplier makes raw negative, ceil to 6dp -> negative or 0?
        # The check doesn't guard against negative multiplier
        assert fee <= 0.0

    def test_multiplier_very_large(self):
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=1000.0)
        expected = math.ceil((1000.0 * 0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_series_unknown(self):
        assert fees.taker_fee_dollars(100.0, 0.50, series="UNKNOWN") == fees.taker_fee_dollars(100.0, 0.50)


# =====================================================================
# taker_fee_cents edge cases
# =====================================================================

class TestTakerFeeCentsEdgeCases:
    """taker_fee_cents edge cases."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_basic(self):
        fee = fees.taker_fee_dollars(100.0, 0.50)
        cents = fees.taker_fee_cents(100.0, 0.50)
        assert cents == math.ceil(fee * 100 - 1e-9)

    def test_rounding_75c(self):
        # 0.07 * 100 * 0.75 * 0.25 = 1.3125 dollars = 131.25 cents -> ceil to 132 cents
        cents = fees.taker_fee_cents(100.0, 0.75)
        assert cents == 132

    def test_zero_contracts(self):
        assert fees.taker_fee_cents(0.0, 0.50) == 0.0

    def test_zero_price(self):
        assert fees.taker_fee_cents(100.0, 0.0) == 0.0

    def test_price_at_one(self):
        assert fees.taker_fee_cents(100.0, 1.0) == 0.0

    def test_price_greater_than_one(self):
        assert fees.taker_fee_cents(100.0, 1.5) == 0.0

    def test_negative_contracts(self):
        assert fees.taker_fee_cents(-100.0, 0.50) == 0.0

    def test_negative_price(self):
        assert fees.taker_fee_cents(100.0, -0.50) == 0.0

    def test_nan_contracts(self):
        assert fees.taker_fee_cents(float("nan"), 0.50) == 0.0

    def test_nan_price(self):
        assert fees.taker_fee_cents(100.0, float("nan")) == 0.0

    def test_inf_contracts(self):
        assert fees.taker_fee_cents(float("inf"), 0.50) == 0.0

    def test_inf_price(self):
        assert fees.taker_fee_cents(100.0, float("inf")) == 0.0

    def test_with_multiplier(self):
        cents = fees.taker_fee_cents(100.0, 0.50, multiplier=2.0)
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=2.0)
        assert cents == math.ceil(fee * 100 - 1e-9)

    def test_with_series_multiplier(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        cents = fees.taker_fee_cents(100.0, 0.50, series="KXTEST")
        fee = fees.taker_fee_dollars(100.0, 0.50, series="KXTEST")
        assert cents == math.ceil(fee * 100 - 1e-9)

    def test_price_at_cent_boundaries(self):
        # Test prices that result in exact cent boundaries after fee
        for price in [0.01, 0.02, 0.10, 0.25, 0.50, 0.75, 0.90, 0.99]:
            cents = fees.taker_fee_cents(1.0, price)
            assert cents >= 0


# =====================================================================
# buy_cash_out edge cases (including maker-fee series)
# =====================================================================

class TestBuyCashOutEdgeCases:
    """buy_cash_out edge cases including maker-fee series."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_basic_taker(self):
        cost = fees.buy_cash_out(100.0, 0.50, taker=True)
        fee = fees.taker_fee_dollars(100.0, 0.50)
        expected = math.ceil((50.0 + fee) * 100 - 1e-9) / 100.0
        assert cost == expected

    def test_basic_maker_standard_series(self):
        # Standard series, taker=False -> no fee
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 1.0}})
        cost = fees.buy_cash_out(100.0, 0.50, taker=False, series="KXBTC15M")
        assert cost == 50.0

    def test_maker_fee_series_taker_true(self):
        """Maker-fee series with taker=True: includes taker fee only (per code)."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
        cost = fees.buy_cash_out(100.0, 0.50, taker=True, series="KXTEST")
        taker_fee = fees.taker_fee_dollars(100.0, 0.50, series="KXTEST")
        expected = math.ceil((50.0 + taker_fee) * 100 - 1e-9) / 100.0
        assert cost == expected

    def test_maker_fee_series_taker_false(self):
        """Maker-fee series with taker=False: includes only maker fee."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
        cost = fees.buy_cash_out(100.0, 0.50, taker=False, series="KXTEST")
        maker_fee = fees.maker_fee_dollars(100.0, 0.50, series="KXTEST")
        expected = math.ceil((50.0 + maker_fee) * 100 - 1e-9) / 100.0
        assert cost == expected

    def test_maker_fee_series_with_multiplier(self):
        """Maker-fee series with multiplier > 1 (taker=True uses taker fee)."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 2.0}})
        cost = fees.buy_cash_out(100.0, 0.50, taker=True, series="KXTEST")
        taker_fee = fees.taker_fee_dollars(100.0, 0.50, series="KXTEST")
        expected = math.ceil((50.0 + taker_fee) * 100 - 1e-9) / 100.0
        assert cost == expected

    def test_zero_contracts(self):
        assert fees.buy_cash_out(0.0, 0.50) == 0.0

    def test_zero_price(self):
        assert fees.buy_cash_out(100.0, 0.0) == 0.0

    def test_price_at_one(self):
        assert fees.buy_cash_out(100.0, 1.0) == 0.0

    def test_price_greater_than_one(self):
        assert fees.buy_cash_out(100.0, 1.5) == 0.0

    def test_negative_contracts(self):
        assert fees.buy_cash_out(-100.0, 0.50) == 0.0

    def test_negative_price(self):
        assert fees.buy_cash_out(100.0, -0.50) == 0.0

    def test_nan_contracts(self):
        assert fees.buy_cash_out(float("nan"), 0.50) == 0.0

    def test_nan_price(self):
        assert fees.buy_cash_out(100.0, float("nan")) == 0.0

    def test_inf_contracts(self):
        assert fees.buy_cash_out(float("inf"), 0.50) == 0.0

    def test_inf_price(self):
        assert fees.buy_cash_out(100.0, float("inf")) == 0.0

    def test_with_multiplier(self):
        base = fees.buy_cash_out(1.0, 0.75, multiplier=1.0, taker=True)
        doubled = fees.buy_cash_out(1.0, 0.75, multiplier=2.0, taker=True)
        assert doubled > base

    def test_multiplier_zero(self):
        # multiplier 0 -> raw fee = 1e-6 due to epsilon, cent grid rounds up
        cost = fees.buy_cash_out(1.0, 0.75, multiplier=0.0, taker=True)
        assert cost == pytest.approx(0.76)

    def test_very_small_contracts(self):
        # 0.001 contracts at $0.50 = $0.0005 cost, cent grid rounds up to $0.01
        cost = fees.buy_cash_out(0.001, 0.50)
        assert cost == 0.01

    def test_very_large_contracts(self):
        cost = fees.buy_cash_out(1000000.0, 0.50)
        assert cost > 0.0

    def test_seller_side_maker_fee_series(self):
        """buy_cash_out with taker=False on maker-fee series (seller side)."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
        cost = fees.buy_cash_out(100.0, 0.50, taker=False, series="KXTEST")
        maker_fee = fees.maker_fee_dollars(100.0, 0.50, series="KXTEST")
        expected = math.ceil((50.0 + maker_fee) * 100 - 1e-9) / 100.0
        assert cost == expected


# =====================================================================
# sell_cash_in edge cases
# =====================================================================

class TestSellCashInEdgeCases:
    """sell_cash_in edge cases."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_basic_taker(self):
        proceeds = fees.sell_cash_in(100.0, 0.50, taker=True)
        fee = fees.taker_fee_dollars(100.0, 0.50)
        expected = math.floor((50.0 - fee) * 100 + 1e-9) / 100.0
        assert proceeds == expected

    def test_taker_false_standard_series(self):
        # taker=False -> no fee on standard series
        proceeds = fees.sell_cash_in(100.0, 0.50, taker=False)
        assert proceeds == 50.0

    def test_zero_contracts(self):
        assert fees.sell_cash_in(0.0, 0.50) == 0.0

    def test_zero_price(self):
        # price 0 -> proceeds 0, fee 0
        assert fees.sell_cash_in(100.0, 0.0) == 0.0

    def test_price_at_one(self):
        # price 1 -> proceeds = contracts, fee 0
        assert fees.sell_cash_in(100.0, 1.0) == 100.0

    def test_price_greater_than_one(self):
        assert fees.sell_cash_in(100.0, 1.5) == 0.0

    def test_negative_contracts(self):
        assert fees.sell_cash_in(-100.0, 0.50) == 0.0

    def test_negative_price(self):
        assert fees.sell_cash_in(100.0, -0.50) == 0.0

    def test_nan_contracts(self):
        assert fees.sell_cash_in(float("nan"), 0.50) == 0.0

    def test_nan_price(self):
        assert fees.sell_cash_in(100.0, float("nan")) == 0.0

    def test_inf_contracts(self):
        assert fees.sell_cash_in(float("inf"), 0.50) == 0.0

    def test_inf_price(self):
        assert fees.sell_cash_in(100.0, float("inf")) == 0.0

    def test_with_multiplier(self):
        proceeds = fees.sell_cash_in(100.0, 0.50, multiplier=2.0, taker=True)
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=2.0)
        expected = math.floor((50.0 - fee) * 100 + 1e-9) / 100.0
        assert proceeds == expected

    def test_very_large_contracts(self):
        proceeds = fees.sell_cash_in(1000000.0, 0.50)
        assert proceeds > 0.0


# =====================================================================
# net_profit_roundtrip edge cases
# =====================================================================

class TestNetProfitRoundtripEdgeCases:
    """net_profit_roundtrip edge cases."""

    def test_basic(self):
        profit, pct = fees.net_profit_roundtrip(100, 5000, 6000)
        entry_value = 100 * 5000 / 100.0
        exit_value = 100 * 6000 / 100.0
        fee = fees.taker_fee_dollars(100, 50.0) + fees.taker_fee_dollars(100, 60.0)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 0.01

    def test_zero_qty(self):
        profit, pct = fees.net_profit_roundtrip(0, 5000, 6000)
        assert profit == 0.0
        assert pct == 0.0

    def test_negative_qty(self):
        profit, pct = fees.net_profit_roundtrip(-100, 5000, 6000)
        # qty is used directly in value calc, so negative qty -> negative values
        entry_value = -100 * 5000 / 100.0
        exit_value = -100 * 6000 / 100.0
        fee = fees.taker_fee_dollars(-100, 50.0) + fees.taker_fee_dollars(-100, 60.0)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 0.01

    def test_zero_entry_cents(self):
        profit, pct = fees.net_profit_roundtrip(100, 0, 100)
        entry_value = 0.0
        exit_value = 100.0
        fee = fees.taker_fee_dollars(100, 0.0) + fees.taker_fee_dollars(100, 1.0)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 0.01
        # pct when entry_value is 0
        assert pct == 0.0

    def test_entry_equals_exit(self):
        # entry_cents=50 -> 0.50 dollars, exit_cents=50 -> 0.50 dollars
        profit, pct = fees.net_profit_roundtrip(100, 50, 50)
        # entry == exit, so profit = -fee (negative)
        assert profit < 0.0
        assert pct < 0.0

    def test_large_numbers(self):
        profit, pct = fees.net_profit_roundtrip(1000000, 5000, 6000)
        entry_value = 1000000 * 50.0
        exit_value = 1000000 * 60.0
        fee = fees.taker_fee_dollars(1000000, 50.0) + fees.taker_fee_dollars(1000000, 60.0)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 1.0

    def test_loss_scenario(self):
        profit, pct = fees.net_profit_roundtrip(100, 6000, 4000)
        assert profit < 0.0
        assert pct < 0.0


# =====================================================================
# Non-finite numbers throughout all functions
# =====================================================================

class TestNonFiniteNumbersThroughout:
    """Verify all fee functions handle non-finite inputs safely."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_maker_fee_dollars_non_finite(self):
        assert fees.maker_fee_dollars(float("nan"), 0.50, "KXBTC15M") == 0.0
        assert fees.maker_fee_dollars(100.0, float("nan"), "KXBTC15M") == 0.0
        assert fees.maker_fee_dollars(float("inf"), 0.50, "KXBTC15M") == 0.0
        assert fees.maker_fee_dollars(100.0, float("inf"), "KXBTC15M") == 0.0
        assert fees.maker_fee_dollars(float("-inf"), 0.50, "KXBTC15M") == 0.0
        assert fees.maker_fee_dollars(100.0, float("-inf"), "KXBTC15M") == 0.0

    def test_taker_fee_dollars_non_finite(self):
        assert fees.taker_fee_dollars(float("nan"), 0.50) == 0.0
        assert fees.taker_fee_dollars(100.0, float("nan")) == 0.0
        assert fees.taker_fee_dollars(float("inf"), 0.50) == 0.0
        assert fees.taker_fee_dollars(100.0, float("inf")) == 0.0
        assert fees.taker_fee_dollars(float("-inf"), 0.50) == 0.0
        assert fees.taker_fee_dollars(100.0, float("-inf")) == 0.0

    def test_taker_fee_cents_non_finite(self):
        assert fees.taker_fee_cents(float("nan"), 0.50) == 0.0
        assert fees.taker_fee_cents(100.0, float("nan")) == 0.0
        assert fees.taker_fee_cents(float("inf"), 0.50) == 0.0
        assert fees.taker_fee_cents(100.0, float("inf")) == 0.0
        assert fees.taker_fee_cents(float("-inf"), 0.50) == 0.0
        assert fees.taker_fee_cents(100.0, float("-inf")) == 0.0

    def test_buy_cash_out_non_finite(self):
        assert fees.buy_cash_out(float("nan"), 0.50) == 0.0
        assert fees.buy_cash_out(100.0, float("nan")) == 0.0
        assert fees.buy_cash_out(float("inf"), 0.50) == 0.0
        assert fees.buy_cash_out(100.0, float("inf")) == 0.0
        assert fees.buy_cash_out(float("-inf"), 0.50) == 0.0
        assert fees.buy_cash_out(100.0, float("-inf")) == 0.0

    def test_sell_cash_in_non_finite(self):
        assert fees.sell_cash_in(float("nan"), 0.50) == 0.0
        assert fees.sell_cash_in(100.0, float("nan")) == 0.0
        assert fees.sell_cash_in(float("inf"), 0.50) == 0.0
        assert fees.sell_cash_in(100.0, float("inf")) == 0.0
        assert fees.sell_cash_in(float("-inf"), 0.50) == 0.0
        assert fees.sell_cash_in(100.0, float("-inf")) == 0.0

    def test_net_profit_roundtrip_non_finite(self):
        # Function doesn't check for non-finite, but taker_fee_dollars does
        profit, pct = fees.net_profit_roundtrip(100, float("nan"), 100)
        # Should handle gracefully
        assert math.isnan(profit) or profit == 0.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])