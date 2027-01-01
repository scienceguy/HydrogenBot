"""Tests for tools/tag_module.py (GAP57-11).

Verifies tag_module: tag normalization/parsing, pure fixtures.
Target scope: tools/tag_module.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import tag_module as tm


# ---------------------------------------------------------------------------
# assign_tag_to_order tests
# ---------------------------------------------------------------------------

class TestAssignTagToOrder:
    def test_existing_tag_carried_forward(self):
        rec = {"tag": "tag:existing-uuid", "ticker": "KXBTC15M"}
        tags = {}
        result = tm.assign_tag_to_order(rec, tags)
        assert result == "tag:existing-uuid"
        assert tags == {}  # nothing added

    def test_existing_tag_none_generates_new(self):
        rec = {"tag": None, "client_order_id": "coid-1"}
        tags = {}
        result = tm.assign_tag_to_order(rec, tags)
        assert result.startswith("tag:")
        assert len(result) == len("tag:") + 36
        assert tags["coid-1"] == result

    def test_client_order_id_propagates_same_tag(self):
        rec1 = {"client_order_id": "coid-1", "ticker": "KXBTC15M"}
        rec2 = {"client_order_id": "coid-1", "ticker": "KXBTC15M"}
        tags = {}
        t1 = tm.assign_tag_to_order(rec1, tags)
        t2 = tm.assign_tag_to_order(rec2, tags)
        assert t1 == t2
        assert len(tags) == 1

    def test_fallback_key_derivation(self):
        rec = {"ticker": "KXBTC15M", "price_dollars": 70.5, "side": "YES", "ts_ms": 1234567890}
        tags = {}
        t1 = tm.assign_tag_to_order(rec, tags)
        rec2 = dict(rec)
        t2 = tm.assign_tag_to_order(rec2, tags)
        assert t1 == t2
        assert t1.startswith("tag:")

    def test_fallback_uses_yes_bid_when_no_price(self):
        rec = {"ticker": "KXBTC15M", "yes_bid": 70, "side": "YES", "ts_ms": 1}
        tags = {}
        result = tm.assign_tag_to_order(rec, tags)
        assert result.startswith("tag:")

    def test_fallback_uses_yes_ask_when_no_price_dollars(self):
        rec = {"ticker": "KXBTC15M", "yes_ask": 71, "side": "NO", "ts_ms": 2}
        tags = {}
        result = tm.assign_tag_to_order(rec, tags)
        assert result.startswith("tag:")

    def test_different_keys_get_different_tags(self):
        rec1 = {"client_order_id": "coid-1"}
        rec2 = {"client_order_id": "coid-2"}
        tags = {}
        t1 = tm.assign_tag_to_order(rec1, tags)
        t2 = tm.assign_tag_to_order(rec2, tags)
        assert t1 != t2


# ---------------------------------------------------------------------------
# tag_l2_event tests
# ---------------------------------------------------------------------------

class TestTagL2Event:
    def test_tag_added_to_copy(self):
        rec = {"client_order_id": "coid-1", "ticker": "KXBTC15M"}
        tags = {}
        result = tm.tag_l2_event(rec, tags)
        assert "tag" in result
        assert result["tag"].startswith("tag:")
        # Original not mutated
        assert "tag" not in rec

    def test_return_is_copy_not_same_object(self):
        rec = {"client_order_id": "coid-1"}
        tags = {}
        result = tm.tag_l2_event(rec, tags)
        assert result is not rec


# ---------------------------------------------------------------------------
# tag_trade_with_order_tag tests
# ---------------------------------------------------------------------------

class TestTagTradeWithOrderTag:
    def test_different_ticker_untagged(self):
        trade = {"ticker": "KXETH15M", "price": 70}
        tags = {"KXBTC15M:70:YES:123": "tag:abc"}
        result = tm.tag_trade_with_order_tag(trade, tags, "KXBTC15M")
        assert "tag" not in result

    def test_exact_price_match_tags_trade(self):
        trade = {"ticker": "KXBTC15M", "price": "70"}
        tags = {"KXBTC15M:70:YES:123": "tag:abc"}
        result = tm.tag_trade_with_order_tag(trade, tags, "KXBTC15M", price_key="price")
        assert result["tag"] == "tag:abc"

    def test_price_cents_rounding_match(self):
        # Order key price in cents (70), trade price 0.70 dollars -> 70 cents
        trade = {"ticker": "KXBTC15M", "price": 0.70}
        tags = {"KXBTC15M:70:YES:123": "tag:abc"}
        result = tm.tag_trade_with_order_tag(trade, tags, "KXBTC15M", price_key="price")
        assert result["tag"] == "tag:abc"

    def test_no_price_field_untagged(self):
        trade = {"ticker": "KXBTC15M"}
        tags = {"KXBTC15M:70:YES:123": "tag:abc"}
        result = tm.tag_trade_with_order_tag(trade, tags, "KXBTC15M")
        assert "tag" not in result

    def test_no_matching_price_untagged(self):
        trade = {"ticker": "KXBTC15M", "price": 99}
        tags = {"KXBTC15M:70:YES:123": "tag:abc"}
        result = tm.tag_trade_with_order_tag(trade, tags, "KXBTC15M")
        assert "tag" not in result

    def test_return_is_copy(self):
        trade = {"ticker": "KXBTC15M", "price": 70}
        tags = {"KXBTC15M:70:YES:123": "tag:abc"}
        result = tm.tag_trade_with_order_tag(trade, tags, "KXBTC15M")
        assert result is not trade


# ---------------------------------------------------------------------------
# tag_l2_snapshot_stream tests
# ---------------------------------------------------------------------------

class TestTagL2SnapshotStream:
    def test_tags_l2_events(self):
        lines = ['{"type": "l2", "client_order_id": "coid-1", "ticker": "KXBTC15M"}']
        tagged, tags = tm.tag_l2_snapshot_stream(lines)
        assert len(tagged) == 1
        rec = __import__("json").loads(tagged[0])
        assert rec["tag"].startswith("tag:")

    def test_tags_trade_events(self):
        lines = ['{"type": "trade", "ticker": "KXBTC15M", "price": "70"}']
        # Pre-seed order tag
        tags = {"KXBTC15M:70:YES:123": "tag:seed"}
        tagged, updated = tm.tag_l2_snapshot_stream(lines, order_tags=tags)
        rec = __import__("json").loads(tagged[0])
        assert rec["tag"] == "tag:seed"

    def test_other_events_pass_through(self):
        lines = ['{"type": "heartbeat", "ts": 1}']
        tagged, tags = tm.tag_l2_snapshot_stream(lines)
        assert tagged == lines

    def test_unparseable_line_passthrough(self):
        lines = ["not json at all"]
        tagged, tags = tm.tag_l2_snapshot_stream(lines)
        assert tagged == lines

    def test_empty_stream(self):
        tagged, tags = tm.tag_l2_snapshot_stream([])
        assert tagged == []
        assert tags == {}

    def test_order_tags_propagated_and_returned(self):
        lines = [
            '{"type": "l2", "client_order_id": "coid-1", "ticker": "KXBTC15M"}',
            '{"type": "l2", "client_order_id": "coid-1", "ticker": "KXBTC15M"}',
        ]
        tagged, tags = tm.tag_l2_snapshot_stream(lines)
        assert len(tags) == 1
        assert "coid-1" in tags

    def test_dict_lines_instead_of_strings(self):
        # json.loads on a dict raises TypeError -> pass through untagged
        lines = [{"type": "l2", "client_order_id": "coid-1"}]
        tagged, tags = tm.tag_l2_snapshot_stream(lines)
        # dict passed through as-is
        assert tagged == lines


# ---------------------------------------------------------------------------
# compute_tag_overhead tests
# ---------------------------------------------------------------------------

class TestComputeTagOverhead:
    def test_default_tag_size(self):
        result = tm.compute_tag_overhead(100)
        assert result["num_rows"] == 100
        assert result["tag_size_bytes"] == 20
        assert result["bytes_per_row"] == 20
        assert result["total_bytes"] == 2000

    def test_custom_tag_size(self):
        result = tm.compute_tag_overhead(50, tag_size_bytes=10)
        assert result["tag_size_bytes"] == 10
        assert result["total_bytes"] == 500

    def test_zero_rows(self):
        result = tm.compute_tag_overhead(0)
        assert result["total_bytes"] == 0
        assert result["bytes_per_second"] == 4000  # 200 * 20
        assert result["bytes_per_minute"] == 240000

    def test_megabytes_per_minute(self):
        result = tm.compute_tag_overhead(1)
        expected_mb = (200 * 20 * 60) / (1024 * 1024)
        assert abs(result["megabytes_per_minute"] - expected_mb) < 1e-9


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
