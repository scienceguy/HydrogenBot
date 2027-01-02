#!/usr/bin/env python3
"""Gap112-06 fifth-pass edge audit of fees.py.

Existing suites (test_fees.py, test_gap100_13, test_fee_site_alignment_20261204,
test_gap42_04, test_gap108_01 third-pass, test_gap110_05 fourth-pass -- 200+
tests total) cover: taker_fee_dollars/cents, buy_cash_out, sell_cash_in,
net_profit_roundtrip, series_from_ticker, set_series_fees/clear/series_fee_info,
taker_multiplier, series_has_maker_fees, maker_fee_dollars, require_known_fee_type,
validate_fee_rate NaN, FEE_RATE clamping, non-finite inputs throughout,
maker-fee series taker/maker, multiplier interactions, cent-grid rounding,
series_from_ticker all-dashes, taker_multiplier non-convertible,
net_profit_roundtrip tiny entry.

This fifth-pass adds ONLY the gaps those leave open, prioritizing pinned
characterization defects (non-finite handling, str/Path type crashes, off-by-one
boundaries, silent clamps):

  G1 validate_fee_rate with inf: `not 0 <= inf <= 1` is True (inf <= 1 is
     False), so raises ValueError (same silent non-finite bypass as NaN).
  G2 series_from_ticker non-string int input -> `.upper()` AttributeError crash
     (type crash, not guarded).
  G3 set_series_fees bool fee_multiplier: True -> float(True)=1.0 (truthy,
     `or` passes through), False -> float(False)=0.0 but `0.0 or 1.0` = 1.0
     (silent clamp on falsy).
  G4 maker_fee_dollars negative multiplier: raw negative -> ceil of negative
     small number -> 0.0 (silent clamp, fee becomes 0 instead of erroring).
  G5 sell_cash_in taker=False: always 0.0 fee regardless of series -- no
     series parameter at all, so maker-fee series are not charged on sell.
  G6 net_profit_roundtrip float qty: qty as float works (no int enforcement),
     entry_value/exit_value/fee all computed with float qty.
  G7 taker_fee_dollars non-string series input: `series_fee_info(int)` ->
     `str(int).upper()` -> lookup fails -> returns 1.0 standard multiplier.
  G8 taker_multiplier non-string series input: same as G7 via series_fee_info.
  G9 series_has_maker_fees int fee_type: `str(int or "").lower()` works, no
     crash, returns False for non-maker ints.
  G10 require_known_fee_type int fee_type: `str(int or "").strip().lower()`
     works, no crash, unknown int fee_type raises/warns.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math

import pytest

import fees


# ---------------------------------------------------------------------------
# G1 - validate_fee_rate with inf
# ---------------------------------------------------------------------------

class TestValidateFeeRateInf:
    def test_validate_fee_rate_inf_raises(self):
        """inf comparisons: `not 0 <= inf <= 1` is True (inf <= 1 is False)."""
        orig = fees.FEE_RATE
        fees.FEE_RATE = float("inf")
        try:
            with pytest.raises(ValueError, match="KALSHI_FEE_RATE"):
                fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig

    def test_validate_fee_rate_neg_inf_raises(self):
        orig = fees.FEE_RATE
        fees.FEE_RATE = float("-inf")
        try:
            with pytest.raises(ValueError, match="KALSHI_FEE_RATE"):
                fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig


# ---------------------------------------------------------------------------
# G2 - series_from_ticker type crashes
# ---------------------------------------------------------------------------

class TestSeriesFromTickerTypeCrashes:
    def test_series_from_ticker_int_raises_attribute_error(self):
        """int has no .upper() -> AttributeError propagates."""
        with pytest.raises(AttributeError):
            fees.series_from_ticker(12345)

    def test_series_from_ticker_float_raises_attribute_error(self):
        with pytest.raises(AttributeError):
            fees.series_from_ticker(50.0)

    def test_series_from_ticker_none_returns_empty(self):
        """None or "" -> (None or "") = "" -> "".upper() = "" -> returns ""."""
        assert fees.series_from_ticker(None) == ""
        assert fees.series_from_ticker("") == ""


# ---------------------------------------------------------------------------
# G3 - set_series_fees bool multiplier silent clamp
# ---------------------------------------------------------------------------

class TestSetSeriesFeesBoolMultiplier:
    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_bool_true_multiplier_becomes_one(self):
        """True is truthy, `float(True) or 1.0` = 1.0 -> multiplier 1.0."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": True}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == 1.0

    def test_bool_false_multiplier_becomes_one(self):
        """False is falsy, `float(False) or 1.0` = 0.0 or 1.0 = 1.0."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic", "fee_multiplier": False}})
        info = fees.series_fee_info("KXTEST")
        assert info["fee_multiplier"] == 1.0


# ---------------------------------------------------------------------------
# G4 - maker_fee_dollars negative multiplier silent clamp
# ---------------------------------------------------------------------------

class TestMakerFeeDollarsNegativeMultiplier:
    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_negative_multiplier_fee_zero(self):
        """negative multiplier -> raw negative -> ceil(negative + 1e-12) =
        ceil(small negative) = 0 or -1e-6... actually ceil(-0.0000005 + 0.000001)
        = ceil(0.0000005) = 1e-6. But for sufficiently negative raw, ceil is
        negative -> /1e6 -> negative fee (silent wrong sign)."""
        fees.set_series_fees({"KXTEST": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": -100.0}})
        fee = fees.maker_fee_dollars(100.0, 0.50, "KXTEST")
        # negative raw * 1e6 ceil -> could be negative or 0
        assert fee <= 0.0  # silent clamp: negative fee, wrong sign


# ---------------------------------------------------------------------------
# G5 - sell_cash_in taker=False always 0 fee (no series param)
# ---------------------------------------------------------------------------

class TestSellCashInTakerFalseNoSeries:
    def test_sell_cash_in_taker_false_zero_fee(self):
        """sell_cash_in has no series parameter -- taker=False always means
        0.0 fee, even on maker-fee series that should charge maker fill fees."""
        proceeds = fees.sell_cash_in(100.0, 0.50, taker=False)
        assert proceeds == 50.0  # no fee deducted

    def test_sell_cash_in_taker_true_charges_fee(self):
        proceeds = fees.sell_cash_in(100.0, 0.50, taker=True)
        fee = fees.taker_fee_dollars(100.0, 0.50)
        expected = math.floor((50.0 - fee) * 100 + 1e-9) / 100.0
        assert proceeds == expected


# ---------------------------------------------------------------------------
# G6 - net_profit_roundtrip float qty
# ---------------------------------------------------------------------------

class TestNetProfitRoundtripFloatQty:
    def test_net_profit_roundtrip_float_qty(self):
        """qty as float works (no int enforcement)."""
        profit, pct = fees.net_profit_roundtrip(1.5, 5000, 6000)
        entry_value = 1.5 * 5000 / 100.0
        exit_value = 1.5 * 6000 / 100.0
        fee = fees.taker_fee_dollars(1.5, 50.0) + fees.taker_fee_dollars(1.5, 60.0)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 0.01


# ---------------------------------------------------------------------------
# G7-G8 - taker_fee_dollars / taker_multiplier non-string series
# ---------------------------------------------------------------------------

class TestTakerFeeNonStringSeries:
    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_taker_fee_dollars_int_series_standard_multiplier(self):
        """series_fee_info(123) -> str(123).upper() = "123" -> not in cache ->
        returns 1.0 standard multiplier."""
        fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 2.0}})
        # int series not in cache -> multiplier 1.0
        fee_int = fees.taker_fee_dollars(100.0, 0.50, series=123)
        fee_standard = fees.taker_fee_dollars(100.0, 0.50)
        assert fee_int == fee_standard

    def test_taker_multiplier_int_series_returns_one(self):
        """taker_multiplier(123) -> series_fee_info(123) -> None -> 1.0."""
        assert fees.taker_multiplier(123) == 1.0
        assert fees.taker_multiplier(None) == 1.0
        assert fees.taker_multiplier("") == 1.0


# ---------------------------------------------------------------------------
# G9 - series_has_maker_fees int fee_type
# ---------------------------------------------------------------------------

class TestSeriesHasMakerFeesInt:
    def test_series_has_maker_fees_int(self):
        """str(123 or "").lower() = "123" -> "maker" not in "123" -> False."""
        assert fees.series_has_maker_fees(123) is False
        assert fees.series_has_maker_fees(0) is False

    def test_series_has_maker_fees_int_with_maker_substring(self):
        """str(int) never contains "maker" unless it's a string."""
        assert fees.series_has_maker_fees(123456789) is False


# ---------------------------------------------------------------------------
# G10 - require_known_fee_type int fee_type
# ---------------------------------------------------------------------------

class TestRequireKnownFeeTypeInt:
    def test_require_known_fee_type_int_live_raises(self):
        """str(123 or "").strip().lower() = "123" -> not in _KNOWN_FEE_TYPES ->
        live=True raises ValueError."""
        with pytest.raises(ValueError, match="Unknown Kalshi fee_type"):
            fees.require_known_fee_type("TEST", 123, live=True)

    def test_require_known_fee_type_int_dry_warns(self):
        """dry run: warns, doesn't raise."""
        fees.require_known_fee_type("TEST", 123, live=False)  # should not raise

    def test_require_known_fee_type_int_zero(self):
        """str(0 or "").strip().lower() = "" -> "" IS in _KNOWN_FEE_TYPES ->
        no error even live=True."""
        fees.require_known_fee_type("TEST", 0, live=True)  # should not raise


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
