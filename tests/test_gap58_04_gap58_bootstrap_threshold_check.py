#!/usr/bin/env python3
"""Gap58-04: DRY-only audit of scripts/bootstrap_threshold_check.py.

Existing suites pin (NOT re-added here):
- test_bootstrap_threshold_check.py: read_live_balance set/float/not_a_number/
  zero/empty/import error; main() below/above/equals threshold/just below/None/
  margin calc/margin pct zero/source flag; module import/threshold from config.

This file adds ONLY the gaps those leave open:
  G1 negative balance: balance < threshold (covered=True), margin_pct negative.
  G2 threshold = 0.0: balance below/above zero threshold.
  G3 config.BOOTSTRAP_BALANCE_THRESHOLD = None: balance < None raises TypeError
     which propagates out of main() (not caught).
  G4 -0.0 balance: falsy, margin_pct = None guard.
Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bootstrap_threshold_check as btc  # noqa: E402


def _run_main(balance_value=None, threshold=10.00, demo_balance="10.34"):
    """Helper: patch config and run main with given balance."""
    config_mock = MagicMock()
    config_mock.BOOTSTRAP_BALANCE_THRESHOLD = threshold
    config_mock.DEMO_BALANCE_DOLLARS = demo_balance
    with patch.dict("sys.modules", {"config": config_mock}):
        with patch("builtins.print") as mock_print:
            args = []
            if balance_value is not None:
                args = ["--balance", str(balance_value)]
            result = btc.main(args)
        return result, mock_print


# =====================================================================
# G1: negative balance
# ---------------------------------------------------------------------------


class TestNegativeBalance:
    def test_negative_balance_covered_exit_0(self):
        """balance=-5.00 < threshold=10.00 -> covered=True, negative margin_pct."""
        result, mock_print = _run_main(balance_value=-5.00, threshold=10.00)
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["status"] == "COVERED"
        assert data["balance"] == -5.00
        assert data["threshold"] == 10.00
        assert data["margin"] == 15.0
        assert data["margin_pct"] == -300.0
        assert data["regime"] == "bootstrap"

    def test_negative_balance_far_below_threshold(self):
        """balance=-100.00, threshold=10.00 -> covered, margin=110.00."""
        result, mock_print = _run_main(balance_value=-100.00, threshold=10.00)
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["margin"] == 110.0


# ---------------------------------------------------------------------------
# G2: threshold = 0.0
# ---------------------------------------------------------------------------


class TestThresholdZero:
    def test_threshold_zero_balance_above_not_covered(self):
        """balance=5.00 < threshold=0.0 -> False -> not covered."""
        result, mock_print = _run_main(balance_value=5.00, threshold=0.0)
        assert result == 2
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is False
        assert data["status"] == "NOT_COVERED"
        assert data["regime"] == "percentage"

    def test_threshold_zero_balance_below_covered(self):
        """balance=-5.00 < threshold=0.0 -> True -> covered."""
        result, mock_print = _run_main(balance_value=-5.00, threshold=0.0)
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["status"] == "COVERED"
        assert data["margin"] == 5.0
        assert data["margin_pct"] == -100.0
        assert data["regime"] == "bootstrap"

    def test_threshold_zero_balance_zero_covered(self):
        """balance=0.0 < threshold=0.0 -> False (0 < 0 is False) -> not covered."""
        result, mock_print = _run_main(balance_value=0.0, threshold=0.0)
        assert result == 2
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is False
        assert data["status"] == "NOT_COVERED"
        assert data["margin"] == 0.0


# ---------------------------------------------------------------------------
# G3: config.BOOTSTRAP_BALANCE_THRESHOLD = None -> TypeError
# ---------------------------------------------------------------------------


class TestThresholdNone:
    def test_threshold_none_raises_typeerror(self):
        """balance < None raises TypeError which propagates out of main()."""
        config_mock = MagicMock()
        config_mock.BOOTSTRAP_BALANCE_THRESHOLD = None
        config_mock.DEMO_BALANCE_DOLLARS = "5.00"
        with patch.dict("sys.modules", {"config": config_mock}):
            with pytest.raises(TypeError):
                btc.main(["--balance", "5.00"])

    def test_threshold_none_balance_none_unknown(self):
        """balance=None, threshold=None: balance is None -> UNKNOWN before
        any comparison, so no TypeError."""
        config_mock = MagicMock()
        config_mock.BOOTSTRAP_BALANCE_THRESHOLD = None
        config_mock.DEMO_BALANCE_DOLLARS = None
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch("builtins.print") as mock_print:
                result = btc.main([])
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is None
        assert data["status"] == "UNKNOWN"
        assert data["threshold"] is None


# ---------------------------------------------------------------------------
# G4: -0.0 balance (falsy)
# ---------------------------------------------------------------------------


class TestNegativeZeroBalance:
    def test_negative_zero_balance_covered_margin_pct_none(self):
        """balance=-0.0 < threshold=10.00 -> True, covered.
        -0.0 is falsy -> margin_pct = None (div by zero guard)."""
        result, mock_print = _run_main(balance_value=-0.0, threshold=10.00)
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["status"] == "COVERED"
        assert data["balance"] == -0.0
        assert data["margin"] == 10.0
        assert data["margin_pct"] is None
        assert data["regime"] == "bootstrap"


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
