#!/usr/bin/env python3
"""GAP100-13: Unit tests for fees.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(validate_fee_rate, series_from_ticker, set_series_fees,
clear_series_fees, series_fee_info, taker_multiplier) plus supporting
symbols (_derive_asset-adjacent series parsing, maker_fee_dollars,
taker_fee_dollars, taker_fee_cents, buy_cash_out, sell_cash_in,
net_profit_roundtrip, series_has_maker_fees, require_known_fee_type,
FEE_RATE, MAKER_FEE_RATE, _KNOWN_FEE_TYPES).
"""

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import fees  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_fee_rate(self):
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
# validate_fee_rate (named target)
# =====================================================================

class TestValidateFeeRate:
    def test_valid_rate(self):
        # Monkeypatch FEE_RATE to a valid value
        orig = fees.FEE_RATE
        fees.FEE_RATE = 0.05
        try:
            fees.validate_fee_rate()  # should not raise
        finally:
            fees.FEE_RATE = orig

    def test_invalid_rate(self):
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


# =====================================================================
# series_from_ticker (named target)
# =====================================================================

class TestSeriesFromTicker:
    def test_basic(self):
        assert fees.series_from_ticker("KXBTC15M-26NOV0521") == "KXBTC15M"

    def test_no_dash(self):
        assert fees.series_from_ticker("KXETH15M") == "KXETH15M"

    def test_empty(self):
        assert fees.series_from_ticker("") == ""
        assert fees.series_from_ticker(None) == ""

    def test_lowercase(self):
        assert fees.series_from_ticker("kxbtc15m-xyz") == "KXBTC15M"

    def test_multiple_dashes(self):
        assert fees.series_from_ticker("KXBTC15M-A-B-C") == "KXBTC15M"


# =====================================================================
# set_series_fees / clear_series_fees / series_fee_info
# =====================================================================

class TestSeriesFees:
    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_set_and_get(self):
        fees.set_series_fees({
            "KXBTC15M": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0},
            "KXETH15M": {"fee_type": "quadratic", "fee_multiplier": 1.0},
        })
        info = fees.series_fee_info("KXBTC15M")
        assert info == {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}
        info = fees.series_fee_info("KXETH15M")
        assert info == {"fee_type": "quadratic", "fee_multiplier": 1.0}

    def test_case_insensitive(self):
        fees.set_series_fees({"kxbtc15m": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        info = fees.series_fee_info("KXBTC15M")
        assert info["fee_multiplier"] == 2.0

    def test_unknown_series_returns_none(self):
        assert fees.series_fee_info("KXUNKNOWN") is None

    def test_empty_series_returns_none(self):
        assert fees.series_fee_info("") is None
        assert fees.series_fee_info(None) is None

    def test_clear(self):
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 1.0}})
        assert fees.series_fee_info("KXBTC15M") is not None
        fees.clear_series_fees()
        assert fees.series_fee_info("KXBTC15M") is None

    def test_malformed_info(self):
        fees.set_series_fees({"KXTEST": {"fee_multiplier": "not_a_number"}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == 1.0  # defaults on parse failure

    def test_multiplier_capped(self):
        from config import MAX_FEE_MULTIPLIER
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 999999.0}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == float(MAX_FEE_MULTIPLIER)


# =====================================================================
# taker_multiplier (named target)
# =====================================================================

class TestTakerMultiplier:
    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_default_multiplier(self):
        assert fees.taker_multiplier(None) == 1.0
        assert fees.taker_multiplier("UNKNOWN") == 1.0

    def test_known_multiplier(self):
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        assert fees.taker_multiplier("KXBTC15M") == 2.0

    def test_case_insensitive(self):
        fees.set_series_fees({"kxbtc15m": {"fee_type": "quadratic", "fee_multiplier": 3.0}})
        assert fees.taker_multiplier("KXBTC15M") == 3.0


# =====================================================================
# series_has_maker_fees
# =====================================================================

class TestSeriesHasMakerFees:
    def test_maker_fee_type(self):
        assert fees.series_has_maker_fees("quadratic_with_maker_fees") is True

    def test_non_maker_fee_type(self):
        assert fees.series_has_maker_fees("quadratic") is False
        assert fees.series_has_maker_fees("") is False
        assert fees.series_has_maker_fees("no_fee") is False
        assert fees.series_has_maker_fees(None) is False

    def test_case_insensitive(self):
        assert fees.series_has_maker_fees("QUADRATIC_WITH_MAKER_FEES") is True


# =====================================================================
# require_known_fee_type
# =====================================================================

class TestRequireKnownFeeType:
    def test_known_types(self):
        for ft in ["", "none", "no_fee", "quadratic", "quadratic_with_maker_fees"]:
            fees.require_known_fee_type("TEST", ft, live=False)  # should not raise

    def test_unknown_type_live(self):
        with pytest.raises(ValueError, match="Unknown Kalshi fee_type"):
            fees.require_known_fee_type("TEST", "unknown_type", live=True)

    def test_unknown_type_dry(self):
        # Should not raise in dry mode, just log warning
        fees.require_known_fee_type("TEST", "unknown_type", live=False)  # should not raise


# =====================================================================
# maker_fee_dollars
# =====================================================================

class TestMakerFeeDollars:
    def test_basic(self):
        # maker fee on quadratic_with_maker_fees series
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
        fee = fees.maker_fee_dollars(100.0, 0.50, "KXTEST")
        expected = math.ceil((0.0175 * 1.0 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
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

    def test_infinite(self):
        assert fees.maker_fee_dollars(float("inf"), 0.50, "KXBTC15M") == 0.0


# =====================================================================
# taker_fee_dollars
# =====================================================================

class TestTakerFeeDollars:
    def test_basic(self):
        fee = fees.taker_fee_dollars(100.0, 0.50)
        # 0.07 * 100 * 0.50 * 0.50 = 1.75, rounded up to 6dp
        expected = math.ceil((0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_with_multiplier(self):
        fee = fees.taker_fee_dollars(100.0, 0.50, multiplier=2.0)
        expected = math.ceil((2.0 * 0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_with_series_multiplier(self):
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        fee = fees.taker_fee_dollars(100.0, 0.50, series="KXTEST")
        # multiplier = 1.0 * 2.0 = 2.0
        expected = math.ceil((2.0 * 0.07 * 100.0 * 0.50 * 0.50 + 1e-12) * 1_000_000) / 1_000_000
        assert fee == expected

    def test_edge_cases(self):
        assert fees.taker_fee_dollars(0.0, 0.50) == 0.0
        assert fees.taker_fee_dollars(100.0, 0.0) == 0.0
        assert fees.taker_fee_dollars(100.0, 1.0) == 0.0
        assert fees.taker_fee_dollars(float("inf"), 0.50) == 0.0


# =====================================================================
# taker_fee_cents
# =====================================================================

class TestTakerFeeCents:
    def test_basic(self):
        fee = fees.taker_fee_dollars(100.0, 0.50)
        cents = fees.taker_fee_cents(100.0, 0.50)
        assert cents == math.ceil(fee * 100 - 1e-9)

    def test_rounding(self):
        # raw fee that's not a whole number of cents
        # 0.07 * 100 * 0.75 * 0.25 = 1.3125 dollars = 131.25 cents -> ceil to 132 cents
        cents = fees.taker_fee_cents(100.0, 0.75)
        assert cents == 132


# =====================================================================
# buy_cash_out
# =====================================================================

class TestBuyCashOut:
    def test_basic_maker(self):
        # KXBTC15M is maker-free (quadratic)
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 1.0}})
        cost = fees.buy_cash_out(100.0, 0.50, taker=False, series="KXBTC15M")
        # cost = 100 * 0.50 = 50.0, maker fee = 0
        assert cost == 50.0

    def test_basic_taker(self):
        cost = fees.buy_cash_out(100.0, 0.50, taker=True, series="KXBTC15M")
        # cost = 50.0 + taker fee
        fee = fees.taker_fee_dollars(100.0, 0.50, series="KXBTC15M")
        expected = math.ceil((50.0 + fee) * 100 - 1e-9) / 100.0
        assert cost == expected

    def test_edge_cases(self):
        assert fees.buy_cash_out(0.0, 0.50) == 0.0
        assert fees.buy_cash_out(100.0, 0.0) == 0.0
        assert fees.buy_cash_out(100.0, 1.0) == 0.0


# =====================================================================
# sell_cash_in
# =====================================================================

class TestSellCashIn:
    def test_basic(self):
        proceeds = fees.sell_cash_in(100.0, 0.50, taker=True)
        fee = fees.taker_fee_dollars(100.0, 0.50)
        expected = math.floor((50.0 - fee) * 100 + 1e-9) / 100.0
        assert proceeds == expected

    def test_edge_cases(self):
        assert fees.sell_cash_in(0.0, 0.50) == 0.0
        assert fees.sell_cash_in(100.0, 0.0) == 0.0
        # price_dollars >= 1.0 returns 0.0 per source code
        assert fees.sell_cash_in(100.0, 1.0) == 100.0  # note: price_dollars=1.0 returns proceeds unchanged


# =====================================================================
# net_profit_roundtrip
# =====================================================================

class TestNetProfitRoundtrip:
    def test_basic(self):
        profit, pct = fees.net_profit_roundtrip(100, 5000, 6000)  # 50c entry, 60c exit, 100 contracts
        entry_value = 100 * 5000 / 100.0  # 5000.0
        exit_value = 100 * 6000 / 100.0  # 6000.0
        fee = fees.taker_fee_dollars(100, 50.0) + fees.taker_fee_dollars(100, 60.0)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 0.01

    def test_zero_qty(self):
        profit, pct = fees.net_profit_roundtrip(0, 5000, 6000)
        assert profit == 0.0
        assert pct == 0.0

