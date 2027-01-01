#!/usr/bin/env python3
"""GAP63-22: Unit tests for trader.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the public symbols that actually exist
in this module: VALUE and get_state(). The three named targets
(clear_resting_orders, start_kalshi_snapshot_publish_loop,
stop_kalshi_snapshot_publish_loop) do not exist in trader.py (confirmed by
repository-wide grep), so they cannot be tested here.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import trader  # noqa: E402


# =====================================================================
# VALUE
# =====================================================================

class TestValue:
    def test_value_is_two(self):
        assert trader.VALUE == 2

    def test_value_is_int(self):
        assert isinstance(trader.VALUE, int)


# =====================================================================
# get_state
# =====================================================================

class TestGetState:
    def test_returns_dict(self):
        result = trader.get_state()
        assert isinstance(result, dict)

    def test_returns_empty(self):
        assert trader.get_state() == {}

    def test_can_be_mutated(self):
        result = trader.get_state()
        result["key"] = "value"
        assert result["key"] == "value"

    def test_returns_new_dict_each_call(self):
        a = trader.get_state()
        b = trader.get_state()
        assert a is not b


# =====================================================================
# Module import
# =====================================================================

class TestModuleImport:
    def test_module_imports(self):
        assert hasattr(trader, "VALUE")
        assert hasattr(trader, "get_state")
        assert callable(trader.get_state)


# =====================================================================
# Named targets do not exist in this module
# =====================================================================

class TestMissingTargets:
    def test_clear_resting_orders_not_defined(self):
        assert not hasattr(trader, "clear_resting_orders")

    def test_start_kalshi_snapshot_publish_loop_not_defined(self):
        assert not hasattr(trader, "start_kalshi_snapshot_publish_loop")

    def test_stop_kalshi_snapshot_publish_loop_not_defined(self):
        assert not hasattr(trader, "stop_kalshi_snapshot_publish_loop")
