"""Tests for markout_recorder.py — pure in-memory, no network, no DB."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Ensure the module is importable from the repo source tree
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import markout_recorder as mr
import config


def _reset_module():
    """Reset module-level state for test isolation."""
    mr._LOG.clear()
    mr._WRITTEN = 0
    mr._book_mids.clear()
    mr._inventory.clear()


def _enable(monkeypatch):
    monkeypatch.setattr(config, "MAKER_DEPTH_ENABLED", True)
    mr._LOG_FILE = Path(tempfile.mktemp(suffix=".jsonl"))


def test_record_fill_noop_when_disabled(monkeypatch):
    """record_fill returns None when MAKER_DEPTH_ENABLED is False."""
    _reset_module()
    monkeypatch.setattr(config, "MAKER_DEPTH_ENABLED", False)
    result = mr.record_fill(market_id="X", side="yes", size=1.0, fill_price=0.5)
    assert result is None


def test_record_fill_basic(monkeypatch):
    """record_fill captures fill fields, depth tier, latency tier."""
    _reset_module()
    _enable(monkeypatch)
    entry = mr.record_fill(
        market_id="M1", side="yes", size=10.0, fill_price=0.60,
        book_mid_at_fill=0.61, order_id="O1", depth_ticks=2,
    )
    assert entry is not None
    assert entry["market_id"] == "M1"
    assert entry["side"] == "yes"
    assert entry["size"] == 10.0
    assert entry["fill_price"] == 0.60
    assert entry["book_mid_at_fill"] == 0.61
    assert entry["order_id"] == "O1"
    assert entry["depth_ticks"] == 2
    assert entry["depth_tier"] == "2"
    assert entry["latency_tier"] == "T1"
    assert entry["type"] == "fill"
    assert "ts" in entry
    # T+0 markout: 0.61 - 0.60 = 0.01
    assert entry["markout_T+0s"] == 0.01


def test_record_fill_no_side(monkeypatch):
    """record_fill with unknown side produces no markout."""
    _reset_module()
    _enable(monkeypatch)
    entry = mr.record_fill(market_id="M1", side="maybe", size=1.0, fill_price=0.5,
                           book_mid_at_fill=0.55)
    assert entry is not None
    assert "markout_T+0s" not in entry


def test_record_fill_inventory(monkeypatch):
    """record_fill updates per-market/side inventory."""
    _reset_module()
    _enable(monkeypatch)
    mr.record_fill(market_id="M1", side="yes", size=10.0, fill_price=0.60)
    mr.record_fill(market_id="M1", side="no", size=5.0, fill_price=0.40)
    mr.record_fill(market_id="M2", side="yes", size=3.0, fill_price=0.70)
    with mr._inventory_lock:
        assert mr._inventory[("M1", "yes")] == 10.0
        assert mr._inventory[("M1", "no")] == -5.0
        assert mr._inventory[("M2", "yes")] == 3.0


def test_tick_records_book_mids(monkeypatch):
    """tick() records book mids per market."""
    _reset_module()
    _enable(monkeypatch)
    mr.tick(book_mid_by_market={"M1": 0.60, "M2": 0.70})
    with mr._book_mids_lock:
        mids = [m for _, m in mr._book_mids["M1"]]
        assert mids == [0.60]
        assert len(mr._book_mids["M1"]) == 1


def test_tick_computes_markout_at_offset(monkeypatch):
    """tick() computes markout at T+1s when a future book mid exists."""
    _reset_module()
    _enable(monkeypatch)
    # Record a fill at T0 (in the past so fill_ts + offset is before tick's now)
    fill_dt = datetime.now(timezone.utc) - timedelta(seconds=30)
    mr._LOG.append({
        "ts": fill_dt.isoformat(),
        "type": "fill",
        "market_id": "M1",
        "side": "yes",
        "size": 10.0,
        "fill_price": 0.60,
        "book_mid_at_fill": 0.61,
        "order_id": "O1",
        "depth_ticks": None,
        "depth_tier": "unknown",
        "latency_tier": "T1",
        "markout_T+0s": 0.01,
    })
    mr._WRITTEN = 1  # don't re-flush the fill entry

    # Now tick with a book mid recorded "now" (which is fill_dt + 30s, well after T+1s)
    mr.tick(book_mid_by_market={"M1": 0.65})

    entry = mr._LOG[0]
    assert "markout_T+1s" in entry
    # 0.65 - 0.60 = 0.05 (adverse for a yes buy)
    assert entry["markout_T+1s"] == 0.05


def test_tick_no_markout_without_future_mid(monkeypatch):
    """tick() does not compute a markout when no future book mid exists."""
    _reset_module()
    _enable(monkeypatch)
    fill_dt = datetime.now(timezone.utc)
    mr._LOG.append({
        "ts": fill_dt.isoformat(),
        "type": "fill",
        "market_id": "M1",
        "side": "yes",
        "size": 10.0,
        "fill_price": 0.60,
        "book_mid_at_fill": 0.61,
        "order_id": "O1",
        "depth_ticks": None,
        "depth_tier": "unknown",
        "latency_tier": "T1",
    })
    mr._WRITTEN = 1

    # Tick with a different market's mid — no mid for M1 at T+1s
    mr.tick(book_mid_by_market={"OTHER": 0.65})

    entry = mr._LOG[0]
    assert "markout_T+1s" not in entry


def test_cycle_summary_disabled(monkeypatch):
    """cycle_summary returns disabled when MAKER_DEPTH_ENABLED is False."""
    _reset_module()
    monkeypatch.setattr(config, "MAKER_DEPTH_ENABLED", False)
    summary = mr.cycle_summary()
    assert summary == {"maker_depth": {"enabled": False}}


def test_cycle_summary_enabled(monkeypatch):
    """cycle_summary returns fills, inventory, and markout stats."""
    _reset_module()
    _enable(monkeypatch)
    mr.record_fill(market_id="M1", side="yes", size=10.0, fill_price=0.60,
                   book_mid_at_fill=0.61)
    mr.record_fill(market_id="M1", side="no", size=5.0, fill_price=0.40)
    mr.tick(book_mid_by_market={"M1": 0.65})
    summary = mr.cycle_summary()
    assert summary["maker_depth"]["enabled"] is True
    assert summary["maker_depth"]["fills"] == 2
    assert "M1|yes" in summary["maker_depth"]["inventory"]
    assert "M1|no" in summary["maker_depth"]["inventory"]
    assert "markout_T+0s" in summary["maker_depth"]["markouts"]
    assert "+1s" in summary["maker_depth"]["markouts"] or "markout_T+1s" in summary["maker_depth"]["markouts"]
    assert summary["maker_depth"]["depth_tiers"] == ["0", "1", "2", "3-5", ">5"]
    assert summary["maker_depth"]["latency_tier"] == "T1"


def test_depth_tier_buckets():
    """_depth_tier buckets correctly."""
    _reset_module()
    assert mr._depth_tier(0) == "0"
    assert mr._depth_tier(1) == "1"
    assert mr._depth_tier(2) == "2"
    assert mr._depth_tier(3) == "3-5"
    assert mr._depth_tier(5) == "3-5"
    assert mr._depth_tier(6) == ">5"
    assert mr._depth_tier(100) == ">5"
    assert mr._depth_tier(None) == "unknown"


def test_markout_for_no_side():
    """_markout_for for a no-side sell."""
    _reset_module()
    # Bought NO at 0.40, target mid 0.35 -> markout = 0.40 - 0.35 = 0.05
    result = mr._markout_for("no", 0.40, 0.35)
    assert result == 0.05


def test_jsonl_output(monkeypatch):
    """Fill entries are written to the JSONL log file."""
    _reset_module()
    _enable(monkeypatch)
    mr.record_fill(market_id="M1", side="yes", size=10.0, fill_price=0.60,
                   book_mid_at_fill=0.61, order_id="O1")
    mr.tick(book_mid_by_market={"M1": 0.65})
    # Force flush by calling _flush directly
    mr._flush()
    assert mr._LOG_FILE.exists()
    lines = mr._LOG_FILE.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) >= 1
    first = json.loads(lines[0])
    assert first["market_id"] == "M1"
    assert first["side"] == "yes"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main(["-v", "--tb=short", __file__]))
