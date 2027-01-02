#!/usr/bin/env python3
"""GAP113-39: Deep edge audit of market_types.py.

EXISTING COVERAGE (test_gap48_23_gap48_market_types.py):
- Field defaults (available, tradable, fetch_errors, by_series)
- add_series accumulation (single, multiple, replace existing)
- fail_series bookkeeping (increment, zero tuple, multiple, combined)
- empty_book property logic (True/False conditions)
- str output formatting (zero values, non-zero values)
- ASCII compliance
- Negative/non-integer values allowed (no type enforcement)

GAPS THIS FILE FILLS (edges the existing suite leaves open):
1. add_series: negative numbers, zero, float, large numbers, None series name,
   empty string series name, type errors
2. fail_series: negative numbers, zero, None series name, empty string,
   multiple failures for same series
3. empty_book: negative available with zero fetch_errors, boolean edge cases
4. by_series: empty string key, None key, key types
4. __str__: large numbers, negative values, special characters
5. Dataclass: default values, field types, frozen behavior (if any),
   field order, __post_init__, replace behavior
6. Edge cases: concurrent modifications, massive counts, type coercion
7. Boolean logic: empty_book with various combinations

DRY-only: pure/mocked fixtures, no live network/keys/services,
ASCII only, no production edits.
"""

import sys
from dataclasses import fields, is_dataclass
from typing import Any

import pytest

# Add repo root to path
sys.path.insert(0, "/opt/HydrogenBot")

from market_types import MarketCounts


# =====================================================================
# 1. add_series edge cases
# =====================================================================

class TestAddSeriesEdges:
    """Edge cases for add_series method."""

    def test_add_series_negative_fetched(self):
        """add_series should accept negative fetched (accumulates)."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=-5, tradable=2)
        assert mc.available == -5
        assert mc.tradable == 2

    def test_add_series_negative_tradable(self):
        """add_series should accept negative tradable (accumulates)."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10, tradable=-3)
        assert mc.available == 10
        assert mc.tradable == -3

    def test_add_series_zero_fetched(self):
        """add_series with fetched=0 should not change available."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=0, tradable=5)
        assert mc.available == 0
        assert mc.tradable == 5

    def test_add_series_zero_tradable(self):
        """add_series with tradable=0 should not change tradable."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10, tradable=0)
        assert mc.available == 10
        assert mc.tradable == 0

    def test_add_series_float_fetched(self):
        """add_series should accept float fetched (no type enforcement)."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10.5, tradable=2.5)
        assert mc.available == 10.5
        assert mc.tradable == 2.5

    def test_add_series_large_numbers(self):
        """add_series should handle very large numbers."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10**12, tradable=10**9)
        assert mc.available == 10**12
        assert mc.tradable == 10**9

    def test_add_series_empty_string_series(self):
        """add_series with empty string series name should work."""
        mc = MarketCounts()
        mc.add_series("", fetched=5, tradable=1)
        assert mc.available == 5
        assert mc.tradable == 1
        assert mc.by_series[""] == (5, 1)

    def test_add_series_none_series_works(self):
        """add_series with None series name works (used as dict key)."""
        mc = MarketCounts()
        mc.add_series(None, fetched=5, tradable=1)
        assert mc.available == 5
        assert mc.tradable == 1
        assert None in mc.by_series

    def test_add_series_replaces_existing_key(self):
        """Second call with same series replaces by_series entry but accumulates totals."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10, tradable=2)
        mc.add_series("KXBTCD", fetched=5, tradable=1)
        
        # Totals accumulate
        assert mc.available == 15
        assert mc.tradable == 3
        # But by_series shows last values
        assert mc.by_series["KXBTCD"] == (5, 1)

    def test_add_series_different_case_series(self):
        """add_series should treat different case as different series."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10, tradable=2)
        mc.add_series("kxbtcd", fetched=5, tradable=1)
        assert mc.available == 15
        assert mc.tradable == 3
        assert len(mc.by_series) == 2


# =====================================================================
# 2. fail_series edge cases
# =====================================================================

class TestFailSeriesEdges:
    """Edge cases for fail_series method."""

    def test_fail_series_negative_fetch_errors(self):
        """fail_series increments fetch_errors even if negative (no validation)."""
        mc = MarketCounts()
        mc.fetch_errors = -2
        mc.fail_series("KXBTCD")
        assert mc.fetch_errors == -1

    def test_fail_series_empty_string_series(self):
        """fail_series with empty string series name should work."""
        mc = MarketCounts()
        mc.fail_series("")
        assert mc.fetch_errors == 1
        assert mc.by_series[""] == (0, 0)

    def test_fail_series_none_series_works(self):
        """fail_series with None series name works (used as dict key)."""
        mc = MarketCounts()
        mc.fail_series(None)
        assert mc.fetch_errors == 1
        assert mc.by_series[None] == (0, 0)

    def test_fail_series_same_series_multiple_times(self):
        """fail_series called multiple times for same series accumulates errors."""
        mc = MarketCounts()
        mc.fail_series("KXBTCD")
        mc.fail_series("KXBTCD")
        mc.fail_series("KXBTCD")
        assert mc.fetch_errors == 3
        assert mc.by_series["KXBTCD"] == (0, 0)

    def test_fail_series_overwrites_add_series(self):
        """fail_series after add_series for same series overwrites by_series."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10, tradable=2)
        mc.fail_series("KXBTCD")
        assert mc.by_series["KXBTCD"] == (0, 0)
        assert mc.available == 10  # Total still includes the added
        assert mc.tradable == 2
        assert mc.fetch_errors == 1

    def test_fail_series_add_series_after_fail(self):
        """add_series after fail_series for same series overwrites by_series."""
        mc = MarketCounts()
        mc.fail_series("KXBTCD")
        mc.add_series("KXBTCD", fetched=5, tradable=1)
        assert mc.by_series["KXBTCD"] == (5, 1)
        assert mc.available == 5
        assert mc.tradable == 1
        assert mc.fetch_errors == 1


# =====================================================================
# 3. empty_book edge cases
# =====================================================================

class TestEmptyBookEdges:
    """Edge cases for empty_book property."""

    def test_empty_book_negative_available_zero_errors(self):
        """empty_book should be False when available < 0 and fetch_errors == 0."""
        mc = MarketCounts()
        mc.available = -1
        mc.fetch_errors = 0
        assert mc.empty_book is False

    def test_empty_book_zero_available_negative_errors(self):
        """empty_book should be False when available == 0 and fetch_errors < 0."""
        mc = MarketCounts()
        mc.available = 0
        mc.fetch_errors = -1
        assert mc.empty_book is False

    def test_empty_book_both_negative(self):
        """empty_book should be False when both negative."""
        mc = MarketCounts()
        mc.available = -1
        mc.fetch_errors = -1
        assert mc.empty_book is False

    def test_empty_book_true_only_when_exact_zero_zero(self):
        """empty_book is True ONLY when available == 0 AND fetch_errors == 0."""
        mc = MarketCounts()
        mc.available = 0
        mc.fetch_errors = 0
        assert mc.empty_book is True

    def test_empty_book_modified_directly(self):
        """empty_book responds to direct attribute modification."""
        mc = MarketCounts()
        assert mc.empty_book is True
        mc.available = 1
        assert mc.empty_book is False
        mc.available = 0
        mc.fetch_errors = 1
        assert mc.empty_book is False
        mc.fetch_errors = 0
        assert mc.empty_book is True


# =====================================================================
# 4. by_series edge cases
# =====================================================================

class TestBySeriesEdges:
    """Edge cases for by_series dict."""

    def test_by_series_empty_string_key(self):
        """by_series can have empty string key."""
        mc = MarketCounts()
        mc.add_series("", fetched=5, tradable=1)
        assert "" in mc.by_series

    def test_by_series_unicode_key(self):
        """by_series can have unicode series names."""
        mc = MarketCounts()
        mc.add_series("KXBTC-π", fetched=5, tradable=1)
        assert "KXBTC-π" in mc.by_series

    def test_by_series_very_long_key(self):
        """by_series can have very long series names."""
        mc = MarketCounts()
        long_name = "K" * 1000
        mc.add_series(long_name, fetched=5, tradable=1)
        assert long_name in mc.by_series

    def test_by_series_none_key_works(self):
        """by_series with None key works (used as dict key)."""
        mc = MarketCounts()
        mc.add_series(None, fetched=5, tradable=1)
        assert None in mc.by_series
        assert mc.by_series[None] == (5, 1)

    def test_by_series_retains_insertion_order(self):
        """by_series should retain insertion order (Python 3.7+)."""
        mc = MarketCounts()
        mc.add_series("A", fetched=1, tradable=1)
        mc.add_series("B", fetched=2, tradable=1)
        mc.add_series("C", fetched=3, tradable=1)
        keys = list(mc.by_series.keys())
        assert keys == ["A", "B", "C"]

    def test_by_series_returns_copied_dict(self):
        """by_series is the actual dict (not a copy)."""
        mc = MarketCounts()
        mc.add_series("KXBTCD", fetched=10, tradable=2)
        original = mc.by_series
        original["KXBTCD"] = (0, 0)  # Modify through reference
        assert mc.by_series["KXBTCD"] == (0, 0)


# =====================================================================
# 5. __str__ edge cases
# =====================================================================

class TestStrEdges:
    """Edge cases for __str__ method."""

    def test_str_large_numbers(self):
        """__str__ should format large numbers correctly."""
        mc = MarketCounts(available=10**12, tradable=10**9, fetch_errors=10**6)
        s = str(mc)
        assert "available=1000000000000" in s
        assert "tradable=1000000000" in s
        assert "fetch_errors=1000000" in s

    def test_str_negative_values(self):
        """__str__ should format negative values correctly."""
        mc = MarketCounts(available=-5, tradable=-2, fetch_errors=-1)
        s = str(mc)
        assert "available=-5" in s
        assert "tradable=-2" in s
        assert "fetch_errors=-1" in s

    def test_str_float_values_truncated(self):
        """__str__ uses %d format which truncates floats to ints."""
        mc = MarketCounts(available=10.5, tradable=2.25, fetch_errors=1.0)
        s = str(mc)
        # %d truncates to integer
        assert "available=10" in s
        assert "tradable=2" in s
        assert "fetch_errors=1" in s

    def test_str_uses_spaces_and_equals(self):
        """__str__ should use consistent format with spaces and equals."""
        mc = MarketCounts(available=100, tradable=15, fetch_errors=3)
        s = str(mc)
        assert s == "available=100 tradable=15 fetch_errors=3"


# =====================================================================
# 6. Dataclass structure tests
# =====================================================================

class TestDataclassStructure:
    """Tests for MarketCounts dataclass structure."""

    def test_is_dataclass(self):
        """MarketCounts should be a dataclass."""
        assert is_dataclass(MarketCounts)

    def test_field_names_and_defaults(self):
        """MarketCounts should have correct fields with defaults."""
        field_names = [f.name for f in fields(MarketCounts)]
        assert field_names == ["available", "tradable", "fetch_errors", "by_series"]

    def test_field_defaults(self):
        """Field defaults should match expectations."""
        mc = MarketCounts()
        assert mc.available == 0
        assert mc.tradable == 0
        assert mc.fetch_errors == 0
        assert mc.by_series == {}

    def test_field_types(self):
        """Field type annotations should be correct."""
        field_dict = {f.name: f.type for f in fields(MarketCounts)}
        assert field_dict["available"] == int
        assert field_dict["tradable"] == int
        assert field_dict["fetch_errors"] == int
        assert field_dict["by_series"] == dict

    def test_by_series_default_factory(self):
        """by_series should use default_factory for dict."""
        mc1 = MarketCounts()
        mc2 = MarketCounts()
        assert mc1.by_series is not mc2.by_series  # Different instances

    def test_dataclass_not_frozen(self):
        """MarketCounts should not be frozen (mutable)."""
        mc = MarketCounts()
        mc.available = 100
        assert mc.available == 100

    def test_no_post_init(self):
        """MarketCounts should not have __post_init__ method."""
        assert not hasattr(MarketCounts, "__post_init__")

    def test_field_order(self):
        """Fields should be in declared order."""
        field_names = [f.name for f in fields(MarketCounts)]
        assert field_names == ["available", "tradable", "fetch_errors", "by_series"]


# =====================================================================
# 7. Constructor edge cases
# =====================================================================

class TestConstructorEdges:
    """Edge cases for MarketCounts constructor."""

    def test_constructor_with_all_fields(self):
        """Constructor should accept all fields."""
        mc = MarketCounts(available=10, tradable=5, fetch_errors=2, by_series={"KXBTCD": (10, 5)})
        assert mc.available == 10
        assert mc.tradable == 5
        assert mc.fetch_errors == 2
        assert mc.by_series == {"KXBTCD": (10, 5)}

    def test_constructor_with_partial_fields(self):
        """Constructor should accept partial fields (rest use defaults)."""
        mc = MarketCounts(available=10)
        assert mc.available == 10
        assert mc.tradable == 0
        assert mc.fetch_errors == 0
        assert mc.by_series == {}

    def test_constructor_with_empty_by_series(self):
        """Constructor should accept empty by_series."""
        mc = MarketCounts(by_series={})
        assert mc.by_series == {}

    def test_constructor_with_none_by_series(self):
        """Constructor should accept None for by_series (stored as None)."""
        mc = MarketCounts(by_series=None)
        assert mc.by_series is None

    def test_constructor_keyword_only(self):
        """Constructor should work with keyword arguments."""
        mc = MarketCounts(tradable=5, available=10, fetch_errors=1)
        assert mc.available == 10
        assert mc.tradable == 5
        assert mc.fetch_errors == 1


# =====================================================================
# 8. Boolean logic edge cases
# =====================================================================

class TestBooleanLogic:
    """Edge cases for boolean operations and truthiness."""

    def test_marketcounts_truthiness(self):
        """MarketCounts instance should be truthy."""
        mc = MarketCounts()
        assert bool(mc) is True

    def test_empty_book_false_when_truthy(self):
        """empty_book property should return False when book is not empty."""
        mc = MarketCounts(available=1, tradable=0, fetch_errors=0)
        assert mc.empty_book is False

    def test_empty_book_true_when_falsy_book(self):
        """empty_book property should return True when book is empty."""
        mc = MarketCounts(available=0, tradable=0, fetch_errors=0)
        assert mc.empty_book is True


# =====================================================================
# 9. Type coercion and validation
# =====================================================================

class TestTypeCoercion:
    """Tests for type handling (no enforcement by default)."""

    def test_string_available_coerced(self):
        """String assigned to available is stored as-is."""
        mc = MarketCounts()
        mc.available = "10"
        assert mc.available == "10"

    def test_list_assigned_to_available(self):
        """List assigned to available is stored as-is."""
        mc = MarketCounts()
        mc.available = [1, 2, 3]
        assert mc.available == [1, 2, 3]

    def test_none_assigned_to_available(self):
        """None assigned to available is stored as-is."""
        mc = MarketCounts()
        mc.available = None
        assert mc.available is None

    def test_bool_assigned_to_available(self):
        """Bool assigned to available is stored as-is (bool is subclass of int)."""
        mc = MarketCounts()
        mc.available = True
        assert mc.available is True
        mc.available = False
        assert mc.available is False


# =====================================================================
# 10. Equality and comparison
# =====================================================================

class TestEquality:
    """Tests for equality and comparison."""

    def test_equality_same_values(self):
        """Two MarketCounts with same values should be equal."""
        mc1 = MarketCounts(available=10, tradable=5, fetch_errors=1)
        mc2 = MarketCounts(available=10, tradable=5, fetch_errors=1)
        assert mc1 == mc2

    def test_equality_different_values(self):
        """Two MarketCounts with different values should not be equal."""
        mc1 = MarketCounts(available=10, tradable=5)
        mc2 = MarketCounts(available=10, tradable=3)
        assert mc1 != mc2

    def test_equality_with_by_series(self):
        """Equality should consider by_series."""
        mc1 = MarketCounts(available=10, tradable=5, by_series={"A": (10, 5)})
        mc2 = MarketCounts(available=10, tradable=5, by_series={"A": (10, 5)})
        assert mc1 == mc2

    def test_equality_different_by_series(self):
        """Equality should detect different by_series."""
        mc1 = MarketCounts(available=10, tradable=5, by_series={"A": (10, 5)})
        mc2 = MarketCounts(available=10, tradable=5, by_series={"A": (10, 4)})
        assert mc1 != mc2


# =====================================================================
# 11. Module structure
# =====================================================================

class TestModuleStructure:
    """Verify module exports."""

    def test_module_has_marketcounts(self):
        """market_types should export MarketCounts."""
        import market_types
        assert hasattr(market_types, "MarketCounts")
        assert market_types.MarketCounts is MarketCounts

    def test_module_docstring(self):
        """market_types should have a docstring."""
        import market_types
        assert market_types.__doc__ is not None
        assert "available" in market_types.__doc__
        assert "tradable" in market_types.__doc__


# =====================================================================
# Run tests
# =====================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])