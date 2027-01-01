#!/usr/bin/env python3
"""Unit tests for scripts/gates_join.py - DRY-only, pure/mocked fixtures."""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import gates_join as mod


class TestLoadJsonl:
    """Tests for load_jsonl function."""

    def test_load_valid_jsonl(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"ticker": "BTC", "side": "yes", "decision": "allow"}\n')
            f.write('{"ticker": "ETH", "side": "no", "decision": "would_block"}\n')
            f.flush()
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert len(result) == 2
            assert result[0]["ticker"] == "BTC"
            assert result[1]["ticker"] == "ETH"
        finally:
            Path(path).unlink()

    def test_load_skips_blank_lines(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"ticker": "BTC"}\n')
            f.write('\n')
            f.write('   \n')
            f.write('{"ticker": "ETH"}\n')
            f.flush()
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert len(result) == 2
        finally:
            Path(path).unlink()

    def test_load_skips_corrupt_json(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"ticker": "BTC"}\n')
            f.write('not valid json\n')
            f.write('{"ticker": "ETH"}\n')
            f.flush()
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert len(result) == 2
        finally:
            Path(path).unlink()

    def test_load_skips_non_dict_objects(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"ticker": "BTC"}\n')
            f.write('["array", "not", "dict"]\n')
            f.write('"just a string"\n')
            f.write('42\n')
            f.write('{"ticker": "ETH"}\n')
            f.flush()
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert len(result) == 2
        finally:
            Path(path).unlink()

    def test_load_file_not_found(self):
        result = mod.load_jsonl("/nonexistent/path.jsonl")
        assert result == []

    def test_load_empty_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("")
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert result == []
        finally:
            Path(path).unlink()

    def test_load_preserves_all_fields(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"ticker": "BTC", "side": "yes", "decision": "allow", "extra": 123, "nested": {"a": 1}}\n')
            f.flush()
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert len(result) == 1
            assert result[0]["extra"] == 123
            assert result[0]["nested"] == {"a": 1}
        finally:
            Path(path).unlink()


class TestJoin:
    """Tests for join function."""

    def test_join_basic(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow"},
            {"ticker": "ETH", "side": "no", "decision": "would_block"},
        ]
        markouts = [
            {"ticker": "BTC", "side": "yes", "markout_cents": 5},
            {"ticker": "ETH", "side": "no", "markout_cents": -3},
        ]

        result = mod.join(gates, markouts)

        assert len(result) == 2
        assert result[0]["gate"]["ticker"] == "BTC"
        assert len(result[0]["fills"]) == 1
        assert result[0]["fills"][0]["markout_cents"] == 5

        assert result[1]["gate"]["ticker"] == "ETH"
        assert len(result[1]["fills"]) == 1
        assert result[1]["fills"][0]["markout_cents"] == -3

    def test_join_latest_gate_wins(self):
        # Multiple gate records for same ticker/side - latest should win
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow", "ts": 1000},
            {"ticker": "BTC", "side": "yes", "decision": "would_block", "ts": 2000},
            {"ticker": "BTC", "side": "yes", "decision": "allow", "ts": 3000},
        ]
        markouts = [
            {"ticker": "BTC", "side": "yes", "markout_cents": 5},
        ]

        result = mod.join(gates, markouts)

        assert len(result) == 1
        assert result[0]["gate"]["decision"] == "allow"  # Latest wins

    def test_join_multiple_fills_same_key(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow"},
        ]
        markouts = [
            {"ticker": "BTC", "side": "yes", "markout_cents": 5, "fill_id": 1},
            {"ticker": "BTC", "side": "yes", "markout_cents": -2, "fill_id": 2},
            {"ticker": "BTC", "side": "yes", "markout_cents": 3, "fill_id": 3},
        ]

        result = mod.join(gates, markouts)

        assert len(result) == 1
        assert len(result[0]["fills"]) == 3
        assert [f["fill_id"] for f in result[0]["fills"]] == [1, 2, 3]

    def test_join_gate_without_markout(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow"},
            {"ticker": "ETH", "side": "no", "decision": "would_block"},
        ]
        markouts = [
            {"ticker": "BTC", "side": "yes", "markout_cents": 5},
        ]

        result = mod.join(gates, markouts)

        assert len(result) == 2
        # BTC has fill
        assert len(result[0]["fills"]) == 1
        # ETH has no fill
        assert result[1]["fills"] == []

    def test_join_markout_without_gate(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow"},
        ]
        markouts = [
            {"ticker": "BTC", "side": "yes", "markout_cents": 5},
            {"ticker": "ETH", "side": "no", "markout_cents": -3},  # No gate for this
        ]

        result = mod.join(gates, markouts)

        assert len(result) == 1  # Only gates produce output rows
        assert len(result[0]["fills"]) == 1

    def test_join_empty_inputs(self):
        result = mod.join([], [])
        assert result == []

    def test_join_only_gates(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow"},
        ]
        markouts = []

        result = mod.join(gates, markouts)

        assert len(result) == 1
        assert result[0]["fills"] == []

    def test_join_missing_ticker_or_side(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow"},
            {"side": "yes", "decision": "allow"},  # Missing ticker
            {"ticker": "ETH", "decision": "allow"},  # Missing side
        ]
        markouts = [
            {"ticker": "BTC", "side": "yes", "markout_cents": 5},
            {"side": "yes", "markout_cents": 3},  # Missing ticker
        ]

        result = mod.join(gates, markouts)

        # Keys with None values will match
        # (None, "yes") matches (None, "yes")
        assert len(result) >= 2


class TestSummarize:
    """Tests for summarize function."""

    def create_join_rows(self):
        """Create sample joined rows for testing."""
        return [
            {
                "gate": {"ticker": "BTC", "side": "yes", "decision": "allow"},
                "fills": [
                    {"markout_cents": 5},
                    {"markout_cents": 3},
                    {"markout_cents": -1},
                ],
            },
            {
                "gate": {"ticker": "ETH", "side": "no", "decision": "would_block"},
                "fills": [
                    {"markout_cents": -2},
                    {"markout_cents": -5},
                ],
            },
            {
                "gate": {"ticker": "SOL", "side": "yes", "decision": "allow"},
                "fills": [],  # No fills
            },
        ]

    def test_summarize_basic(self):
        rows = self.create_join_rows()
        result = mod.summarize(rows)

        assert "allow" in result
        assert "would_block" in result

        # allow cohort: 2 candidates (BTC + SOL), 3 fills total
        allow = result["allow"]
        assert allow["candidates"] == 2
        assert allow["fills"] == 3
        assert allow["fill_rate"] == 3 / 2  # 1.5
        assert allow["mean_markout_cents"] == (5 + 3 - 1) / 3  # 2.333...
        assert allow["win_rate"] == 2 / 3  # 2 positive out of 3

        # would_block cohort: 1 candidate (ETH), 2 fills
        wb = result["would_block"]
        assert wb["candidates"] == 1
        assert wb["fills"] == 2
        assert wb["fill_rate"] == 2 / 1  # 2.0
        assert wb["mean_markout_cents"] == (-2 - 5) / 2  # -3.5
        assert wb["win_rate"] == 0  # 0 positive out of 2

    def test_summarize_skips_none_markouts(self):
        rows = [
            {
                "gate": {"decision": "allow"},
                "fills": [
                    {"markout_cents": 5},
                    {"markout_cents": None},
                    {"markout_cents": 3},
                ],
            }
        ]
        result = mod.summarize(rows)

        allow = result["allow"]
        assert allow["fills"] == 2  # Only 2 non-None
        assert allow["mean_markout_cents"] == 4.0  # (5+3)/2

    def test_summarize_empty_rows(self):
        result = mod.summarize([])
        assert result == {}

    def test_summarize_no_fills(self):
        rows = [
            {"gate": {"decision": "allow"}, "fills": []},
        ]
        result = mod.summarize(rows)

        assert "allow" in result
        assert result["allow"]["candidates"] == 1
        assert result["allow"]["fills"] == 0
        assert result["allow"]["mean_markout_cents"] is None
        assert result["allow"]["median_markout_cents"] is None
        assert result["allow"]["win_rate"] is None
        assert result["allow"]["fill_rate"] == 0.0

    def test_summarize_unknown_decision(self):
        rows = [
            {"gate": {}, "fills": [{"markout_cents": 5}]},  # No decision key
        ]
        result = mod.summarize(rows)

        assert "unknown" in result
        assert result["unknown"]["candidates"] == 1


class TestFmt:
    """Tests for _fmt helper function."""

    def test_fmt_none(self):
        assert mod._fmt(None) == "-"
        assert mod._fmt(None, pct=True) == "-"

    def test_fmt_positive(self):
        assert mod._fmt(5.0) == "+5.00"
        assert mod._fmt(5.5) == "+5.50"

    def test_fmt_negative(self):
        assert mod._fmt(-3.0) == "-3.00"
        assert mod._fmt(-3.5) == "-3.50"

    def test_fmt_zero(self):
        assert mod._fmt(0.0) == "+0.00"

    def test_fmt_percentage(self):
        assert mod._fmt(0.5, pct=True) == "50.0%"
        assert mod._fmt(1.0, pct=True) == "100.0%"
        assert mod._fmt(0.0, pct=True) == "0.0%"
        assert mod._fmt(-0.5, pct=True) == "-50.0%"

    def test_fmt_small_values(self):
        assert mod._fmt(0.01) == "+0.01"
        assert mod._fmt(0.001) == "+0.00"  # Rounds to 2 decimals


class TestPrintReport:
    """Tests for print_report function."""

    def test_print_report_empty(self, capsys):
        mod.print_report({})
        captured = capsys.readouterr()
        assert "No gate records yet" in captured.out

    def test_print_report_with_data(self, capsys):
        cohorts = {
            "allow": {
                "candidates": 10,
                "fills": 15,
                "fill_rate": 1.5,
                "mean_markout_cents": 2.5,
                "median_markout_cents": 3.0,
                "win_rate": 0.6,
            },
            "would_block": {
                "candidates": 5,
                "fills": 8,
                "fill_rate": 1.6,
                "mean_markout_cents": -1.5,
                "median_markout_cents": -2.0,
                "win_rate": 0.25,
            },
        }
        mod.print_report(cohorts)
        captured = capsys.readouterr()
        assert "allow" in captured.out
        assert "would_block" in captured.out
        assert "10" in captured.out  # candidates
        assert "+2.50" in captured.out  # mean markout
        assert "60.0%" in captured.out  # win rate

    def test_print_report_sorts_would_block_first(self, capsys):
        cohorts = {
            "allow": {"candidates": 10, "fills": 5, "fill_rate": 0.5, "mean_markout_cents": 1, "median_markout_cents": 1, "win_rate": 0.5},
            "would_block": {"candidates": 5, "fills": 3, "fill_rate": 0.6, "mean_markout_cents": -1, "median_markout_cents": -1, "win_rate": 0.3},
        }
        mod.print_report(cohorts)
        captured = capsys.readouterr()
        # would_block should appear before allow in output
        wb_pos = captured.out.find("would_block")
        allow_pos = captured.out.find("allow")
        assert wb_pos < allow_pos


class TestMain:
    """Tests for main CLI entry point."""

    def test_main_default_paths(self):
        with patch("gates_join.load_jsonl", return_value=[]), \
             patch("gates_join.summarize", return_value={}), \
             patch("gates_join.print_report") as mock_print:
            result = mod.main([])
        assert result == 0
        mock_print.assert_called_once_with({})

    def test_main_custom_paths(self):
        with patch("gates_join.load_jsonl", return_value=[]) as mock_load, \
             patch("gates_join.summarize", return_value={}), \
             patch("gates_join.print_report") as mock_print:
            result = mod.main(["--gates", "custom_gates.jsonl", "--markout", "custom_markout.jsonl"])
        assert result == 0
        # load_jsonl called with custom paths
        assert mock_load.call_args_list[0][0][0] == "custom_gates.jsonl"
        assert mock_load.call_args_list[1][0][0] == "custom_markout.jsonl"

    def test_main_json_flag(self):
        with patch("gates_join.load_jsonl", return_value=[]), \
             patch("gates_join.summarize", return_value={"allow": {}}), \
             patch("builtins.print") as mock_print:
            result = mod.main(["--json"])
        assert result == 0
        # Should print JSON
        mock_print.assert_called_once()
        printed = mock_print.call_args[0][0]
        assert "allow" in printed

    def test_main_integration(self):
        """Integration test with actual file I/O."""
        with tempfile.TemporaryDirectory() as tmpdir:
            gates_file = Path(tmpdir) / "gates.jsonl"
            markout_file = Path(tmpdir) / "markout.jsonl"

            gates_file.write_text('{"ticker": "BTC", "side": "yes", "decision": "allow"}\n')
            markout_file.write_text('{"ticker": "BTC", "side": "yes", "markout_cents": 5}\n')

            with patch("sys.argv", ["gates_join.py", "--gates", str(gates_file), "--markout", str(markout_file)]), \
                 patch("builtins.print") as mock_print:
                result = mod.main()

            assert result == 0
            mock_print.assert_called()


class TestEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_load_jsonl_handles_unicode(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False, encoding="utf-8") as f:
            f.write('{"ticker": "BTC", "note": "cafe seal"}\n')
            path = f.name

        try:
            result = mod.load_jsonl(path)
            assert len(result) == 1
            assert result[0]["note"] == "cafe seal"
        finally:
            Path(path).unlink()

    def test_join_preserves_all_gate_fields(self):
        gates = [
            {"ticker": "BTC", "side": "yes", "decision": "allow", "extra_field": "value", "nested": {"a": 1}},
        ]
        markouts = [{"ticker": "BTC", "side": "yes", "markout_cents": 5}]

        result = mod.join(gates, markouts)
        assert result[0]["gate"]["extra_field"] == "value"
        assert result[0]["gate"]["nested"] == {"a": 1}

    def test_summarize_median(self):
        rows = [
            {
                "gate": {"decision": "allow"},
                "fills": [
                    {"markout_cents": 1},
                    {"markout_cents": 5},
                    {"markout_cents": 3},
                ],
            }
        ]
        result = mod.summarize(rows)
        # median of [1, 3, 5] is 3
        assert result["allow"]["median_markout_cents"] == 3.0

    def test_summarize_median_even_count(self):
        rows = [
            {
                "gate": {"decision": "allow"},
                "fills": [
                    {"markout_cents": 1},
                    {"markout_cents": 5},
                ],
            }
        ]
        result = mod.summarize(rows)
        # median of [1, 5] is 3
        assert result["allow"]["median_markout_cents"] == 3.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])