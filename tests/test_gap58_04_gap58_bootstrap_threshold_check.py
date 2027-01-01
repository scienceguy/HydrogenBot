#!/usr/bin/env python3
"""GAP58-04: Unit tests for scripts/bootstrap_threshold_check.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover:
- read_live_balance() - config.DEMO_BALANCE_DOLLARS read, None on failure
- main() - --balance flag, threshold comparison, exit codes (0 covered, 2 not)
- Module constant BOOTSTRAP_BALANCE_THRESHOLD via config mock

config is imported inside functions (not at module level), so tests mock
sys.modules["config"] rather than patching btc.config.
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bootstrap_threshold_check as btc  # noqa: E402


# =====================================================================
# read_live_balance (named target)
# =====================================================================

class TestReadLiveBalance:
    def test_returns_balance_when_config_set(self):
        with patch.dict("sys.modules", {"config": MagicMock(DEMO_BALANCE_DOLLARS="12.55")}):
            result = btc.read_live_balance()
            assert result == 12.55

    def test_returns_balance_when_config_float(self):
        with patch.dict("sys.modules", {"config": MagicMock(DEMO_BALANCE_DOLLARS=10.34)}):
            result = btc.read_live_balance()
            assert result == 10.34

    def test_returns_none_when_config_missing(self):
        mock_config = MagicMock()
        mock_config.DEMO_BALANCE_DOLLARS = "not_a_number"
        with patch.dict("sys.modules", {"config": mock_config}):
            result = btc.read_live_balance()
            assert result is None

    def test_returns_none_when_config_zero(self):
        with patch.dict("sys.modules", {"config": MagicMock(DEMO_BALANCE_DOLLARS=0.0)}):
            result = btc.read_live_balance()
            assert result is None

    def test_returns_none_when_config_empty_string(self):
        with patch.dict("sys.modules", {"config": MagicMock(DEMO_BALANCE_DOLLARS="")}):
            result = btc.read_live_balance()
            assert result is None

    def test_import_error_returns_none(self):
        with patch.dict("sys.modules", {"config": None}):
            result = btc.read_live_balance()
            assert result is None

    def test_never_raises(self):
        mock_config = MagicMock()
        mock_config.DEMO_BALANCE_DOLLARS = "not_a_number"
        with patch.dict("sys.modules", {"config": mock_config}):
            result = btc.read_live_balance()
            assert result is None


# =====================================================================
# main() - named target
# =====================================================================

class TestMain:
    def _run_main(self, balance_value=None, threshold=10.00, demo_balance="10.34"):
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

    def test_balance_below_threshold_covered_exit_0(self):
        result, mock_print = self._run_main(balance_value=5.00, threshold=10.00)
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["status"] == "COVERED"
        assert data["balance"] == 5.00
        assert data["threshold"] == 10.00
        assert data["regime"] == "bootstrap"

    def test_balance_above_threshold_not_covered_exit_2(self):
        result, mock_print = self._run_main(balance_value=12.55, threshold=10.00)
        assert result == 2
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is False
        assert data["status"] == "NOT_COVERED"
        assert data["balance"] == 12.55
        assert data["threshold"] == 10.00
        assert data["regime"] == "percentage"
        assert "BOOTSTRAP DISENGAGED" in data["action"]

    def test_balance_equals_threshold_not_covered_exit_2(self):
        # covered = balance < threshold (strict), so equal is NOT covered
        result, mock_print = self._run_main(balance_value=10.00, threshold=10.00)
        assert result == 2
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is False
        assert data["status"] == "NOT_COVERED"
        assert data["margin"] == 0.0

    def test_balance_just_below_threshold_covered(self):
        result, mock_print = self._run_main(balance_value=9.99, threshold=10.00)
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["status"] == "COVERED"
        assert data["regime"] == "bootstrap"

    def test_balance_none_unknown_exit_0(self):
        # No --balance flag, read_live_balance returns None
        config_mock = MagicMock()
        config_mock.BOOTSTRAP_BALANCE_THRESHOLD = 10.00
        config_mock.DEMO_BALANCE_DOLLARS = None
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch("builtins.print") as mock_print:
                result = btc.main([])
        assert result == 0
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is None
        assert data["status"] == "UNKNOWN"
        # UNKNOWN result has no "balance" key
        assert data.get("balance") is None

    def test_margin_calculation(self):
        result, mock_print = self._run_main(balance_value=7.50, threshold=10.00)
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["margin"] == 2.5
        assert data["margin_pct"] == 33.33  # 2.5 / 7.50 * 100

    def test_margin_pct_zero_balance(self):
        # balance=0 means covered (0 < threshold), margin_pct = None (div by zero guard)
        result, mock_print = self._run_main(balance_value=0.0, threshold=10.00)
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["ok"] is True
        assert data["margin_pct"] is None

    def test_source_flag(self):
        result, mock_print = self._run_main(balance_value=5.00, threshold=10.00)
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["source"] == "--balance flag"

    def test_source_live_read(self):
        config_mock = MagicMock()
        config_mock.BOOTSTRAP_BALANCE_THRESHOLD = 10.00
        config_mock.DEMO_BALANCE_DOLLARS = "5.00"
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch("builtins.print") as mock_print:
                result = btc.main([])
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data["source"] == "live config read"
        assert data["balance"] == 5.00


# =====================================================================
# Module import / BOOTSTRAP_BALANCE_THRESHOLD via config
# =====================================================================

class TestModuleImport:
    def test_module_imports_without_config(self):
        # The module should import cleanly even without config at module level
        # (config is imported inside functions)
        assert btc is not None

    def test_threshold_comes_from_config(self):
        config_mock = MagicMock()
        config_mock.BOOTSTRAP_BALANCE_THRESHOLD = 25.00
        result, _ = run_main_with_config(config_mock, balance_value=10.00)
        assert result == 0  # 10.00 < 25.00 -> covered


# =====================================================================
# Helper
# =====================================================================

def run_main_with_config(config_mock, balance_value=None):
    """Helper: patch config and run main with given balance."""
    with patch.dict("sys.modules", {"config": config_mock}):
        with patch("builtins.print"):
            args = ["--balance", str(balance_value)] if balance_value is not None else []
            return btc.main(args), None