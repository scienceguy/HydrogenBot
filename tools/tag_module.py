#!/usr/bin/env python3
"""
Tagged-Order Probe Module

Assigns UUID4 tags to orders in the recorder log, propagates them through
L2 snapshot updates, and tags fill events with the originating order's tag.

Tag format: tag:<uuid4> embedded as a JSON field in order events.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional


def assign_tag_to_order(rec: Dict[str, Any], existing_tags: Dict[str, str]) -> str:
    """
    Assign a UUID4 tag to an order event.

    If the order already has a tag (carried forward from a previous snapshot),
    return the existing tag. Otherwise, generate a new UUID4 tag.

    Args:
        rec: The order event dict (L2 snapshot row).
        existing_tags: Dict mapping order identifiers to their tags, for
                       propagation across snapshots.

    Returns:
        The tag string (e.g. "tag:550e8400-e29b-41d4-a716-446655440000").
    """
    # Check if the event already has a tag
    if "tag" in rec and rec["tag"] is not None:
        # Carry forward existing tag
        return rec["tag"]

    # Determine an order identifier from the event
    # Use client_order_id if available, otherwise derive from price+side+time
    coid = rec.get("client_order_id")
    if coid and str(coid).strip():
        # Use client_order_id as the key for tag propagation
        if coid not in existing_tags:
            existing_tags[coid] = f"tag:{uuid.uuid4()}"
        return existing_tags[coid]

    # Fall back to deriving a key from price, side, and timestamp
    # This is less ideal but handles cases where client_order_id is null
    price = rec.get("price_dollars", rec.get("yes_bid") or rec.get("yes_ask"))
    side = rec.get("side", "")
    ts = rec.get("ts_ms", rec.get("ts", 0))

    key = f"{rec.get('ticker', '')}:{price}:{side}:{ts}"
    if key not in existing_tags:
        existing_tags[key] = f"tag:{uuid.uuid4()}"
    return existing_tags[key]


def tag_l2_event(rec: Dict[str, Any], order_tags: Dict[str, str]) -> Dict[str, Any]:
    """
    Tag a single L2 snapshot event with an order tag.

    Args:
        rec: The L2 event dict.
        order_tags: Dict mapping order identifiers to their tags.

    Returns:
        The event dict with a "tag" field added.
    """
    tag = assign_tag_to_order(rec, order_tags)
    # Make a copy to avoid mutating the original
    result = dict(rec)
    result["tag"] = tag
    return result


def tag_trade_with_order_tag(
    trade: Dict[str, Any],
    order_tags: Dict[str, str],
    ticker: str,
    price_key: str = "price",
) -> Dict[str, Any]:
    """
    Tag a trade event with the originating order's tag.

    Matches the trade to an order tag based on ticker and price proximity.
    If no matching tag is found, the trade is untagged (tag omitted or None).

    Args:
        trade: The trade event dict.
        order_tags: Dict mapping order identifiers to their tags.
        ticker: The market ticker.
        price_key: The price field to use for matching.

    Returns:
        The trade dict with a "tag" field added if a matching order tag is found.
    """
    trade_ticker = trade.get("ticker", "")
    if trade_ticker != ticker:
        # Different ticker - no matching order tags
        result = dict(trade)
        return result

    trade_price = trade.get(price_key)
    if trade_price is None:
        result = dict(trade)
        return result

    # Try to match by exact price
    for key, tag in order_tags.items():
        # key format: "ticker:price:side:ts"
        parts = key.split(":")
        if len(parts) >= 2 and parts[0] == ticker and parts[1] == str(trade_price):
            result = dict(trade)
            result["tag"] = tag
            return result

    # Try partial match by price rounding (cents)
    try:
        trade_price_cents = int(round(float(trade_price) * 100))
    except (ValueError, TypeError):
        trade_price_cents = None
    for key, tag in order_tags.items():
        parts = key.split(":")
        if len(parts) >= 2 and parts[0] == ticker:
            try:
                key_price_cents = int(parts[1])
                if key_price_cents == trade_price_cents:
                    result = dict(trade)
                    result["tag"] = tag
                    return result
            except (ValueError, IndexError):
                continue

    # No matching tag found - return without tag
    result = dict(trade)
    return result


def tag_l2_snapshot_stream(
    lines,
    order_tags: Optional[Dict[str, str]] = None,
) -> tuple:
    """
    Process a stream of L2 JSONL lines, tagging order events and propagating tags.

    Args:
        lines: Iterable of JSONL line strings (or parsed dicts).
        order_tags: Existing tag dict for propagation (None for new session).

    Returns:
        Tuple of (tagged_lines, order_tags) where tagged_lines are the
        JSONL strings with tags embedded, and order_tags is the updated
        propagation dict.
    """
    if order_tags is None:
        order_tags = {}

    tagged_lines = []

    for line in lines:
        # Try to parse as JSON
        try:
            rec = json.loads(line)
        except Exception:
            # If we can't parse, pass through untagged
            tagged_lines.append(line)
            continue

        if rec.get("type") == "l2":
            # L2 order event - assign/tag and propagate
            tagged = tag_l2_event(rec, order_tags)
            tagged_lines.append(json.dumps(tagged, separators=(",", ":")))
        elif rec.get("type") == "trade":
            # Trade event - tag with originating order's tag
            ticker = rec.get("ticker", "")
            tagged = tag_trade_with_order_tag(rec, order_tags, ticker)
            tagged_lines.append(json.dumps(tagged, separators=(",", ":")))
        else:
            # Other events pass through untagged
            tagged_lines.append(line)

    return tagged_lines, order_tags


def compute_tag_overhead(num_rows: int, tag_size_bytes: int = 20) -> Dict[str, Any]:
    """
    Compute the tag overhead for a given number of rows.

    Args:
        num_rows: Number of rows (order events).
        tag_size_bytes: Size of the tag in bytes (default 20 per design).

    Returns:
        Dict with overhead calculations.
    """
    bytes_per_row = tag_size_bytes
    total_bytes = num_rows * tag_size_bytes
    # Design estimates: ~200 orders/second
    rows_per_second = 200
    bytes_per_second = rows_per_second * tag_size_bytes
    bytes_per_minute = bytes_per_second * 60

    return {
        "num_rows": num_rows,
        "tag_size_bytes": tag_size_bytes,
        "bytes_per_row": bytes_per_row,
        "total_bytes": total_bytes,
        "bytes_per_second": bytes_per_second,
        "bytes_per_minute": bytes_per_minute,
        "megabytes_per_minute": bytes_per_minute / (1024 * 1024),
    }