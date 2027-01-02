#!/usr/bin/env python3
"""Gap110-05 fourth-pass edge audit of fees.py.

Existing suites (test_fees.py, test_gap100_13, test_fee_site_alignment_20261204,
test_gap42_04, test_gap108_01 third-pass -- 200+ tests total) pin the primary
surface, including:

  taker_fee_dollars/cents, buy_cash_out, sell_cash_in, net_profit_roundtrip,
  series_from_ticker, set_series_fees/clear/series_fee_info, taker_multiplier,
  series_has_maker_fees, maker_fee_dollars, require_known_fee_type,
  validate_fee_rate, FEE_RATE clamping, non-finite inputs throughout,
  maker-fee series taker/maker paths, multiplier interactions, cent-grid
  rounding.

This file adds ONLY the gaps those leave open:

  G1 validate_fee_rate with NaN: `not 0 <= float("nan") <= 1` is True (NaN
     comparisons always return False), so it raises ValueError.
  G2 series_from_ticker with all-dashes input ("---"): split("-", 1)[0] is "",
     upper() is "", returns empty string.
  G3 taker_multiplier with non-convertible fee_multiplier: directly injecting
     {"fee_multiplier": "abc"} into _SERIES_FEES makes float("abc") raise
     ValueError (defensive path not reachable via set_series_fees).
  G4 net_profit_roundtrip pct with tiny non-zero entry_value: division by a
     very small entry_value produces a huge pct (no overflow, just large).

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math

import pytest

import fees


# ---------------------------------------------------------------------------
# G1 - validate_fee_rate with NaN
# ---------------------------------------------------------------------------

class TestValidateFeeRateNan:
    """validate_fee_rate: NaN comparison edge case."""

    def test_validate_fee_rate_nan_raises(self):
        """NaN fails both 0 <= nan and nan <= 1, so the guard raises."""
        orig = fees.FEE_RATE
        fees.FEE_RATE = float("nan")
        try:
            with pytest.raises(ValueError, match="KALSHI_FEE_RATE"):
                fees.validate_fee_rate()
        finally:
            fees.FEE_RATE = orig


# ---------------------------------------------------------------------------
# G2 - series_from_ticker all-dashes input
# ---------------------------------------------------------------------------

class TestSeriesFromTickerAllDashes:
    """series_from_ticker: all-dashes input returns empty string."""

    def test_all_dashes_returns_empty(self):
        """"---".split("-", 1)[0] is "", upper() is "", returns ""."""
        assert fees.series_from_ticker("---") == ""
        assert fees.series_from_ticker("-----") == ""


# ---------------------------------------------------------------------------
# G3 - taker_multiplier with non-convertible fee_multiplier
# ---------------------------------------------------------------------------

class TestTakerMultiplierNonConvertible:
    """taker_multiplier: defensive path when fee_multiplier is not numeric."""

    def setup_method(self):
        fees.clear_series_fees()

    def teardown_method(self):
        fees.clear_series_fees()

    def test_taker_multiplier_non_convertible_raises(self):
        """Directly injecting a non-convertible fee_multiplier into
        _SERIES_FEES makes float("abc") raise ValueError."""
        fees._SERIES_FEES["KXTEST"] = {"fee_type": "quadratic", "fee_multiplier": "abc"}
        with pytest.raises(ValueError):
            fees.taker_multiplier("KXTEST")


# ---------------------------------------------------------------------------
# G4 - net_profit_roundtrip pct with tiny non-zero entry_value
# ---------------------------------------------------------------------------

class TestNetProfitRoundtripTinyEntry:
    """net_profit_roundtrip: pct calculation with tiny entry_value."""

    def test_net_profit_roundtrip_tiny_entry_huge_pct(self):
        """entry_value very small but non-zero -> huge pct, no crash."""
        profit, pct = fees.net_profit_roundtrip(1, 1, 99)
        # entry_value = 0.01, exit_value = 0.99, fee = taker on both legs
        entry_value = 1 * 1 / 100.0
        exit_value = 1 * 99 / 100.0
        fee = fees.taker_fee_dollars(1, 0.01) + fees.taker_fee_dollars(1, 0.99)
        expected_profit = exit_value - entry_value - fee
        assert abs(profit - expected_profit) < 1e-9
        # pct = profit / entry_value * 100, entry_value=0.01 -> large pct
        assert pct == pytest.approx(profit / entry_value * 100.0, abs=1e-6)
        assert abs(pct) > 1.0  # definitely non-trivial pct


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
