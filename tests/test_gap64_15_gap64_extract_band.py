#!/usr/bin/env python3
"""GAP64-15: Unit tests for tools/extract_band.py.

Focus: public symbols not yet referenced by tests:
  * print_band_summary(result) - prints human-readable summary
  * measure_tag_overhead() - measures tag overhead
  * Core logic: extract_maker_fill_band(tagged_lines, price_band_width)
  * Helpers: _price_cents, _side_is_maker

Covers: core logic, boundaries, malformed/empty input, pure/mocked fixtures.
DRY-only, ASCII, compile-clean. No live network/keys/services.
"""

import json
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

# Mock tag_module BEFORE importing extract_band (module-level import)
mock_tag_module = MagicMock()
sys.modules["tag_module"] = mock_tag_module

import extract_band as eb  # noqa: E402


# --- Test class: _price_cents ----------------------------------------------

class TestPriceCents:
    """_price_cents: convert price (float or "0.xx" string) to integer cents."""

    def test_float_price(self):
        assert eb._price_cents(0.55) == 55

    def test_string_price(self):
        assert eb._price_cents("0.55") == 55

    def test_int_price(self):
        assert eb._price_cents(50) == 5000

    def test_none_price(self):
        assert eb._price_cents(None) is None

    def test_invalid_string(self):
        assert eb._price_cents("not-a-price") is None

    def test_boundary_values(self):
        assert eb._price_cents(0.0) == 0
        assert eb._price_cents(1.0) == 100
        assert eb._price_cents(0.01) == 1


# --- Test class: _side_is_maker --------------------------------------------

class TestSideIsMaker:
    """_side_is_maker: determine if a trade was a maker or taker."""

    def test_maker_at_bid(self):
        assert eb._side_is_maker("yes", 50, 50, 60) is True

    def test_taker_above_bid(self):
        assert eb._side_is_maker("yes", 51, 50, 60) is False

    def test_taker_no_bid(self):
        assert eb._side_is_maker("yes", 50, None, 60) is False

    def test_maker_at_zero_bid(self):
        assert eb._side_is_maker("yes", 0, 0, 60) is True


# --- Test class: extract_maker_fill_band -----------------------------------

class TestExtractMakerFillBand:
    """extract_maker_fill_band: core extraction logic."""

    def test_empty_input(self):
        result = eb.extract_maker_fill_band([])
        assert result["rows_in"] == 0
        assert result["total_n"] == 0
        assert result["overall_asymmetry"] == 0.0
        assert result["buckets"] == []

    def test_invalid_json_lines_skipped(self):
        result = eb.extract_maker_fill_band(["not json", "also not json"])
        assert result["rows_in"] == 0
        assert result["total_n"] == 0

    def test_non_trade_records_skipped(self):
        lines = [
            json.dumps({"type": "l2", "price": "50.00"}),
            json.dumps({"type": "trade", "price": "50.00", "tag": "tag:abc", "raw": {}}),
        ]
        result = eb.extract_maker_fill_band(lines)
        assert result["total_n"] == 0

    def test_trade_without_outcome_skipped(self):
        lines = [
            json.dumps({
                "type": "trade",
                "price": "50.00",
                "tag": "tag:abc",
                "raw": {},
            }),
        ]
        result = eb.extract_maker_fill_band(lines)
        assert result["total_n"] == 0

    def test_basic_loser_winner_counts(self):
        lines = []
        for i in range(50):
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": i < 30,
                "tag": f"tag:loser{i}",
                "raw": {"taker_outcome_side": "no"},
            }))
        for i in range(40):
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": i < 20,
                "tag": f"tag:winner{i}",
                "raw": {"taker_outcome_side": "yes"},
            }))
        result = eb.extract_maker_fill_band(lines)
        assert result["total_n"] == 90
        assert len(result["buckets"]) == 1
        b = result["buckets"][0]
        assert b["band_center_cents"] == 5000
        assert b["n_loser"] == 50
        assert b["n_winner"] == 40
        assert b["filled_loser"] == 30
        assert b["filled_winner"] == 20
        assert b["fill_rate_loser"] == 0.6
        assert b["fill_rate_winner"] == 0.5
        assert b["asymmetry"] == 0.1
        assert b["verdict"] == "significant"

    def test_negative_asymmetry(self):
        lines = []
        for i in range(50):
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": i < 10,
                "tag": f"tag:loser{i}",
                "raw": {"taker_outcome_side": "no"},
            }))
        for i in range(50):
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": i < 40,
                "tag": f"tag:winner{i}",
                "raw": {"taker_outcome_side": "yes"},
            }))
        result = eb.extract_maker_fill_band(lines)
        b = result["buckets"][0]
        assert b["fill_rate_loser"] == 0.2
        assert b["fill_rate_winner"] == 0.8
        assert b["asymmetry"] == -0.6

    def test_price_band_grouping(self):
        lines = []
        for i in range(40):
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": True,
                "tag": f"tag:loser{i}",
                "raw": {"taker_outcome_side": "no"},
            }))
        for i in range(40):
            lines.append(json.dumps({
                "type": "trade",
                "price": "55.00",
                "filled": True,
                "tag": f"tag:winner{i}",
                "raw": {"taker_outcome_side": "yes"},
            }))
        result = eb.extract_maker_fill_band(lines)
        assert len(result["buckets"]) == 2
        assert result["buckets"][0]["band_center_cents"] == 5000
        assert result["buckets"][1]["band_center_cents"] == 5500

    def test_custom_band_width(self):
        lines = []
        for i in range(40):
            lines.append(json.dumps({
                "type": "trade",
                "price": "55.00",
                "filled": True,
                "tag": f"tag:loser{i}",
                "raw": {"taker_outcome_side": "no"},
            }))
        result = eb.extract_maker_fill_band(lines, price_band_width=25)
        assert result["buckets"][0]["band_center_cents"] == 5500
        assert result["buckets"][0]["width_cents"] == 25

    def test_outcome_fallback_to_side(self):
        lines = [
            json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": True,
                "tag": "tag:winner1",
                "side": "yes",
            }),
        ]
        result = eb.extract_maker_fill_band(lines)
        assert result["buckets"][0]["n_winner"] == 1
        assert result["buckets"][0]["n_loser"] == 0

    def test_outcome_invalid_skipped(self):
        lines = [
            json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": True,
                "tag": "tag:x",
                "raw": {"taker_outcome_side": "maybe"},
                "side": "maybe",
            }),
        ]
        result = eb.extract_maker_fill_band(lines)
        assert result["total_n"] == 0

    def test_overall_asymmetry_weighted(self):
        lines = []
        for i in range(50):
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": i < 40,
                "tag": f"tag:loser{i}",
                "raw": {"taker_outcome_side": "no"},
            }))
            lines.append(json.dumps({
                "type": "trade",
                "price": "50.00",
                "filled": i < 20,
                "tag": f"tag:winner{i}",
                "raw": {"taker_outcome_side": "yes"},
            }))
            lines.append(json.dumps({
                "type": "trade",
                "price": "60.00",
                "filled": i < 10,
                "tag": f"tag:loser{i+100}",
                "raw": {"taker_outcome_side": "no"},
            }))
            lines.append(json.dumps({
                "type": "trade",
                "price": "60.00",
                "filled": i < 40,
                "tag": f"tag:winner{i+100}",
                "raw": {"taker_outcome_side": "yes"},
            }))
        result = eb.extract_maker_fill_band(lines)
        assert result["overall_asymmetry"] == -0.1


# --- Test class: print_band_summary -----------------------------------------

class TestPrintBandSummary:
    """print_band_summary: print human-readable summary."""

    def test_print_basic(self, capsys):
        result = {
            "buckets": [
                {
                    "band_center_cents": 5000,
                    "width_cents": 10,
                    "n_loser": 50,
                    "n_winner": 40,
                    "total_n": 90,
                    "filled_loser": 30,
                    "filled_winner": 20,
                    "fill_rate_loser": 0.6,
                    "fill_rate_winner": 0.5,
                    "asymmetry": 0.1,
                    "verdict": "significant",
                },
            ],
            "overall_asymmetry": 0.1,
            "total_n": 90,
            "funnel": {"rows_in": 90, "resolvable": 1, "in_split": 1},
        }
        eb.print_band_summary(result)
        out = capsys.readouterr().out
        assert "Maker Fill Band Summary" in out
        assert "Overall asymmetry" in out
        assert "Band center (c)" in out
        assert "5000" in out
        assert "significant" in out

    def test_print_empty_buckets(self, capsys):
        result = {
            "buckets": [],
            "overall_asymmetry": 0.0,
            "total_n": 0,
            "funnel": {"rows_in": 0, "resolvable": 0, "in_split": 0},
        }
        eb.print_band_summary(result)
        out = capsys.readouterr().out
        assert "Maker Fill Band Summary" in out
        assert "Overall asymmetry (fill|LOSER - fill|WINNER): 0.0" in out


# --- Test class: measure_tag_overhead --------------------------------------

class TestMeasureTagOverhead:
    """measure_tag_overhead: measure tag overhead."""

    def test_measure_tag_overhead_returns_true(self, monkeypatch):
        mock_tag_module.compute_tag_overhead.return_value = {
            "num_rows": 1000000,
            "tag_size_bytes": 20,
            "bytes_per_row": 20,
            "total_bytes": 20000000,
            "bytes_per_second": 4000,
            "bytes_per_minute": 240000,
            "megabytes_per_minute": 0.2288818359375,
        }
        result = eb.measure_tag_overhead()
        assert result is True