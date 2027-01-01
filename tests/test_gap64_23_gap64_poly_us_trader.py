"""
GAP64-23: DRY-only audit tests for poly_us_trader.py untested public symbols.

Focus: maker_refusal_reason() at line 924 - a public function used in live mode
maker-entry rejection attribution.

Classes tested:
- unquoted          - bid or ask is None (or not a number)
- locked_or_crossed - bid >= ask: no maker price can rest between them
- sub_2tick_spread  - spread narrower than MAKER_MIN_SPREAD_TICKS (2 ticks)
- valid_maker_price - defensive: the rule would have returned a price
"""

import pytest

# poly_us_trader imports polymarket_us_client, which imports the polymarket_us
# SDK at module level; the SDK is optional, so skip instead of erroring.
pytest.importorskip("polymarket_us")

from poly_us_trader import maker_refusal_reason, MAKER_TICK, MAKER_MIN_SPREAD_TICKS


class TestMakerRefusalReason:
    """Tests for the maker_refusal_reason public function."""

    def test_unquoted_when_bid_is_none(self):
        """Unquoted: bid is None means no bid liquidity."""
        book = {"bbo": {"yes_bid": None, "yes_ask": 0.50}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "unquoted"
        assert "bid=None" in detail
        assert "ask=" in detail
        assert "spread_ticks=None" in detail
        assert "class=unquoted" in detail

    def test_unquoted_when_ask_is_none(self):
        """Unquoted: ask is None means no ask liquidity."""
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": None}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "unquoted"
        assert "bid=" in detail
        assert "ask=None" in detail
        assert "spread_ticks=None" in detail

    def test_unquoted_when_both_none(self):
        """Unquoted: both bid and ask None (bidDepth=0/askDepth=0 books)."""
        book = {"bbo": {"yes_bid": None, "yes_ask": None}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "unquoted"
        assert "bid=None" in detail
        assert "ask=None" in detail

    def test_unquoted_when_book_is_empty_dict(self):
        """Unquoted: empty book dict has no bid/ask."""
        book = {}
        cls, detail = maker_refusal_reason(book, "no")
        assert cls == "unquoted"
        assert "spread_ticks=None" in detail

    def test_unquoted_when_bbo_is_none(self):
        """Unquoted: bbo is explicitly None."""
        book = {"bbo": None}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "unquoted"

    def test_unquoted_when_values_are_not_numbers(self):
        """Unquoted: string values that can't convert to float become None."""
        book = {"bbo": {"yes_bid": "not-a-price", "yes_ask": 0.50}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "unquoted"
        # detail shows the raw value (not- price) before float conversion failed
        assert "bid=not-a-price" in detail

    def test_locked_or_crossed_when_bid_equals_ask(self):
        """Locked: bid equals ask means no spread exists."""
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.50}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "locked_or_crossed"
        assert "spread_ticks=0.0" in detail

    def test_locked_or_crossed_when_bid_above_ask(self):
        """Crossed: bid above ask is a market state error."""
        book = {"bbo": {"yes_bid": 0.75, "yes_ask": 0.25}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "locked_or_crossed"
        # spread is negative since bid > ask
        assert "spread_ticks" in detail

    def test_sub_2tick_spread_at_1_tick(self):
        """Sub-2tick: spread of 1 tick is too narrow for maker pricing."""
        # 1 tick spread: (0.51 - 0.50) / 0.01 = 1.0 tick
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.51}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "sub_2tick_spread"
        assert "spread_ticks=1.0" in detail

    def test_sub_2tick_spread_at_15_ticks(self):
        """Sub-2tick: spread of 1.5 ticks rounds to 1 tick."""
        # spread of 0.015 would give 1.5 ticks, but with bid=0.50 ask=0.515
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.515}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "sub_2tick_spread"

    def test_valid_maker_price_at_2_ticks(self):
        """Valid: spread of exactly 2 ticks is the minimum valid spread."""
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.52}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"
        assert "spread_ticks=2.0" in detail

    def test_valid_maker_price_at_3_ticks(self):
        """Valid: spread of 3 ticks is valid for maker pricing."""
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.53}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"
        assert "spread_ticks=3.0" in detail

    def test_valid_maker_price_larger_spread(self):
        """Valid: wider spreads are always fine for maker pricing."""
        book = {"bbo": {"yes_bid": 0.40, "yes_ask": 0.90}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"
        assert "spread_ticks=50.0" in detail

    def test_side_parameter_accepted(self):
        """Both YES and NO sides are accepted (side param unused but valid)."""
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.52}}
        cls_yes, _ = maker_refusal_reason(book, "yes")
        cls_no, _ = maker_refusal_reason(book, "no")
        # Both should return valid_maker_price
        assert cls_yes == "valid_maker_price"
        assert cls_no == "valid_maker_price"

    def test_detail_format_contains_all_fields(self):
        """Detail string contains bid, ask, spread_ticks, and class."""
        book = {"bbo": {"yes_bid": 0.25, "yes_ask": 0.75}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert "bid=" in detail
        assert "ask=" in detail
        assert "spread_ticks=" in detail
        assert "class=" in detail
        assert cls in detail  # class appears in detail string

    def test_detail_shows_raw_values_when_none(self):
        """Detail shows raw bid_raw/ask_raw when values are None."""
        book = {"bbo": {"yes_bid": None, "yes_ask": None}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "unquoted"
        # When bid/ask are None, raw values (None) should appear in detail
        assert "bid=None" in detail
        assert "ask=None" in detail

    def test_detail_shows_rounded_values(self):
        """Detail shows rounded (4 decimal places) bid/ask values."""
        # 0.12345 rounds to 0.1234
        book = {"bbo": {"yes_bid": 0.12345, "yes_ask": 0.56789}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"
        assert "0.1235" in detail  # 0.12345 rounded to 4 decimals
        assert "0.5679" in detail  # 0.56789 rounded to 4 decimals


class TestMakerRefusalReasonEdgeCases:
    """Edge case tests for maker_refusal_reason."""

    def test_book_without_bbo_key_uses_entire_book(self):
        """When book has no 'bbo' key, the entire dict is treated as bbo."""
        book = {"yes_bid": 0.50, "yes_ask": 0.52}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"

    def test_bbo_wrong_type_uses_entire_book(self):
        """When bbo is not a dict, the book itself is used for extraction."""
        book = {"bbo": "invalid", "yes_bid": 0.50, "yes_ask": 0.52}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"

    def test_very_small_spread_just_below_threshold(self):
        """Spread just under MAKER_MIN_SPREAD_TICKS * TICK is sub_2tick_spread."""
        # MAKER_MIN_SPREAD_TICKS = 2, MAKER_TICK = 0.01
        # Threshold is 2 * 0.01 - 1e-9 = 0.02 - epsilon
        # So 0.0199999 is still sub_2tick (it's < 0.02)
        book = {"bbo": {"yes_bid": 0.4900001, "yes_ask": 0.5099999}}
        cls, detail = maker_refusal_reason(book, "yes")
        # (0.5099999 - 0.4900001) = 0.0199998 < 0.02 - 1e-9
        assert cls == "sub_2tick_spread"

    def test_very_small_spread_just_above_threshold(self):
        """Spread just above MAKER_MIN_SPREAD_TICKS * TICK is valid."""
        # 0.0200001 > 0.02 - 1e-9
        book = {"bbo": {"yes_bid": 0.49, "yes_ask": 0.5100001}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"

    def test_zero_bid_and_ask_returns_sub_2tick_spread(self):
        """Zero values are valid floats, spread of 0.01 = 1 tick is sub_2tick_spread."""
        book = {"bbo": {"yes_bid": 0.0, "yes_ask": 0.01}}
        cls, detail = maker_refusal_reason(book, "yes")
        # 0.0 is a valid float, spread is 0.01 = 1 tick which is sub_2tick
        assert cls == "sub_2tick_spread"
        assert "spread_ticks=1.0" in detail

    def test_negative_prices_handled(self):
        """Negative prices would be unusual but the function processes them."""
        book = {"bbo": {"yes_bid": -0.01, "yes_ask": 0.01}}
        cls, detail = maker_refusal_reason(book, "yes")
        # bid < ask, so should be valid_maker_price or sub_2tick depending on spread
        # -0.01 to 0.01 = 0.02, which is exactly 2 ticks (the threshold)
        # So it should be valid_maker_price
        assert cls == "valid_maker_price"

    def test_integer_price_strings_converted(self):
        """String integers are properly converted to floats."""
        book = {"bbo": {"yes_bid": "50", "yes_ask": "52"}}  # Treated as 0.50, 0.52 if parsed correctly
        # Actually, these will be parsed as 50.0 and 52.0, giving a huge spread
        cls, detail = maker_refusal_reason(book, "yes")
        # 52.0 - 50.0 = 2.0, which is way more than 2 ticks
        assert cls == "valid_maker_price"

    def test_whitespace_numeric_strings(self):
        """Whitespace around numeric strings is handled."""
        book = {"bbo": {"yes_bid": " 0.50 ", "yes_ask": " 0.52 "}}
        cls, detail = maker_refusal_reason(book, "yes")
        assert cls == "valid_maker_price"


class TestMakerRefusalReasonIntegration:
    """Integration tests showing maker_refusal_reason matches price_for_maker_entry behavior."""

    def test_unquoted_matches_price_for_maker_entry_none(self):
        """When maker fails due to unquoted, both functions report unquoted."""
        from poly_us_trader import price_for_maker_entry

        book = {"bbo": {"yes_bid": None, "yes_ask": 0.50}}
        price = price_for_maker_entry(book, "yes")
        cls, detail = maker_refusal_reason(book, "yes")

        assert price is None  # price_for_maker_entry returns None
        assert cls == "unquoted"  # maker_refusal_reason reports unquoted

    def test_locked_or_crossed_matches_price_for_maker_entry_none(self):
        """When maker fails due to locked/crossed, both functions return None."""
        from poly_us_trader import price_for_maker_entry

        book = {"bbo": {"yes_bid": 0.75, "yes_ask": 0.25}}
        price = price_for_maker_entry(book, "yes")
        cls, detail = maker_refusal_reason(book, "yes")

        assert price is None
        assert cls == "locked_or_crossed"

    def test_sub_2tick_spread_matches_price_for_maker_entry_none(self):
        """When maker fails due to sub-2tick spread, both return None."""
        from poly_us_trader import price_for_maker_entry

        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.51}}
        price = price_for_maker_entry(book, "yes")
        cls, detail = maker_refusal_reason(book, "yes")

        assert price is None
        assert cls == "sub_2tick_spread"

    def test_valid_maker_price_returns_price_and_valid_class(self):
        """When spread is valid, price_for_maker_entry returns a price and
        maker_refusal_reason reports valid_maker_price (defensive case)."""
        from poly_us_trader import price_for_maker_entry

        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.52}}
        price = price_for_maker_entry(book, "yes")
        cls, detail = maker_refusal_reason(book, "yes")

        assert price is not None
        assert cls == "valid_maker_price"
        # Price should be the middle tick
        assert price == 0.51