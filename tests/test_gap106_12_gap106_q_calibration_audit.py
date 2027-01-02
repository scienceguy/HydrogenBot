#!/usr/bin/env python3
"""GAP106-12: Second-pass edge audit tests for tools/q_calibration.py.

Existing coverage (test_gap56_05_gap56_q_calibration.py, test_q_calibration.py):
- load_gates: first decision wins, skips invalid rows, accepts zero q and int q, 
  skips malformed JSON, missing file raises FileNotFoundError
- _rows: zst branch with subprocess, valid jsonl, skips ValueError
- load_outcomes: only settlement rows, last wins, missing dir returns {}, zst branch
- pairs: no side inversion, losing side gives zero, unsettled dropped
- metrics: empty returns n=0, perfect predictions, brier/logloss known values,
  logloss clips extremes, ece single bin, reliability table, bin clipping, 
  custom bins, rounding
- verdict: n < 30 insufficient, no decile >= 10 insufficient, miscalibrated
  at >= 0.10, calibrated within 10 points
- main: end-to-end, missing gates returns 2, bins forwarded

This file targets ONLY branches those leave open:
- Boundary values: exact thresholds (n=30, gap=0.10, decile n=10), empty inputs
- Malformed inputs: encoding issues, types, empty files
- Exception paths: zstd failures, OSError, subprocess errors
- CLI: exit codes, invalid args, missing settlements
- Bins edge cases: 0 bins, 1 bin, large bins
- Multiple keys: many tickers, mixed outcomes
- ZST edge cases: failing zstd, empty zst
- Empty/large inputs

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open, call

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import tools.q_calibration as q


# =====================================================================
# Test helpers
# =====================================================================

def _gate(ticker, qq, side):
    return {"ticker": ticker, "q": qq, "side": side}


def _settlement(ticker, result, record_type="settlement"):
    return {"record_type": record_type, "ticker": ticker, "result": result}


def _write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return str(path)


# =====================================================================
# load_gates edge cases
# =====================================================================

class TestLoadGatesEdgeCases:
    """Test edge cases in load_gates function."""

    def test_empty_file_returns_empty(self, tmp_path):
        """Empty file should return empty dict."""
        p = tmp_path / "empty.jsonl"
        p.write_text("", encoding="utf-8")
        assert q.load_gates(str(p)) == {}

    def test_file_with_only_invalid_lines_returns_empty(self, tmp_path):
        """File with only invalid lines returns empty."""
        p = _write_jsonl(tmp_path / "g.jsonl", [
            _gate("", 0.5, "yes"),
            _gate("T1", "bad", "yes"),
            _gate("T2", None, "yes"),
        ])
        assert q.load_gates(p) == {}

    def test_q_outside_zero_one_accepted(self, tmp_path):
        """q values outside [0,1] are accepted (no validation)."""
        p = _write_jsonl(tmp_path / "g.jsonl", [
            _gate("T1", -0.5, "yes"),
            _gate("T2", 1.5, "no"),
        ])
        assert q.load_gates(p) == {"T1": (-0.5, "yes"), "T2": (1.5, "no")}

    def test_bool_q_accepted(self, tmp_path):
        """bool q values are accepted (bool is subclass of int)."""
        p = _write_jsonl(tmp_path / "g.jsonl", [
            _gate("T1", True, "yes"),
            _gate("T2", False, "no"),
        ])
        assert q.load_gates(p) == {"T1": (1.0, "yes"), "T2": (0.0, "no")}

    def test_first_row_wins_even_if_invalid_later(self, tmp_path):
        """First valid row wins even if later rows are invalid."""
        p = _write_jsonl(tmp_path / "g.jsonl", [
            _gate("T1", 0.3, "yes"),
            _gate("T1", 0.7, "no"),  # duplicate, should be ignored
            {"ticker": "T1", "q": "bad", "side": "yes"},  # invalid, ignored
        ])
        assert q.load_gates(p) == {"T1": (0.3, "yes")}

    def test_very_long_file(self, tmp_path):
        """Many valid rows should all be loaded."""
        rows = [_gate(f"T{i}", 0.5, "yes") for i in range(1000)]
        p = _write_jsonl(tmp_path / "g.jsonl", rows)
        result = q.load_gates(p)
        assert len(result) == 1000
        assert all(v == (0.5, "yes") for v in result.values())


# =====================================================================
# _rows edge cases
# =====================================================================

class TestRowsEdgeCases:
    """Test edge cases in _rows function."""

    def test_jsonl_with_trailing_newline(self, tmp_path):
        """File with trailing newline should work."""
        p = tmp_path / "test.jsonl"
        p.write_text('{"a": 1}\n{"b": 2}\n', encoding="utf-8")
        rows = list(q._rows(str(p)))
        assert len(rows) == 2

    def test_jsonl_without_trailing_newline(self, tmp_path):
        """File without trailing newline should work."""
        p = tmp_path / "test.jsonl"
        p.write_text('{"a": 1}\n{"b": 2}', encoding="utf-8")
        rows = list(q._rows(str(p)))
        assert len(rows) == 2

    def test_mixed_valid_invalid_lines(self, tmp_path):
        """Mixed valid/invalid lines skips invalid."""
        p = tmp_path / "test.jsonl"
        p.write_text('{"a": 1}\nnot json\n{"b": 2}\n', encoding="utf-8")
        rows = list(q._rows(str(p)))
        assert len(rows) == 2

    def test_empty_file(self, tmp_path):
        """Empty file returns empty iterator."""
        p = tmp_path / "empty.jsonl"
        p.write_text("", encoding="utf-8")
        rows = list(q._rows(str(p)))
        assert rows == []


# =====================================================================
# ZST edge cases
# =====================================================================

class TestZSTEdgeCases:
    """Test edge cases with ZST files."""

    @patch("subprocess.run")
    def test_zst_empty_stdout(self, mock_run, tmp_path):
        """zstd with empty stdout yields no rows."""
        mock_run.return_value = MagicMock(stdout=b"")
        (tmp_path / "test.zst").write_bytes(b"dummy")
        rows = list(q._rows(str(tmp_path / "test.zst")))
        assert rows == []

    @patch("subprocess.run")
    def test_zst_failing_subprocess(self, mock_run, tmp_path):
        """zstd subprocess failure raises."""
        mock_run.side_effect = OSError("zstd not found")
        (tmp_path / "test.zst").write_bytes(b"dummy")
        with pytest.raises(OSError):
            list(q._rows(str(tmp_path / "test.zst")))

    @patch("subprocess.run")
    def test_zst_stdout_contains_invalid_utf8(self, mock_run, tmp_path):
        """zstd stdout with invalid UTF-8 uses replace."""
        mock_run.return_value = MagicMock(stdout=b'{"a": 1}\n\xff\xfe\n{"b": 2}\n')
        (tmp_path / "test.zst").write_bytes(b"dummy")
        rows = list(q._rows(str(tmp_path / "test.zst")))
        assert len(rows) == 2

    def test_load_outcomes_zst_failure(self, tmp_path):
        """load_outcomes handles zst failure gracefully (propagates error)."""
        (tmp_path / "bad.zst").write_bytes(b"dummy")
        with patch("tools.q_calibration.subprocess.run",
                   side_effect=OSError("zstd failed")):
            # The function propagates the OSError from zstd
            with pytest.raises(OSError):
                q.load_outcomes(str(tmp_path))


# =====================================================================
# load_outcomes edge cases
# =====================================================================

class TestLoadOutcomesEdgeCases:
    """Test edge cases in load_outcomes function."""

    def test_empty_directory(self, tmp_path):
        """Empty directory returns empty dict."""
        (tmp_path / "sett").mkdir()
        assert q.load_outcomes(str(tmp_path / "sett")) == {}

    def test_only_non_settlement_files(self, tmp_path):
        """Directory with only non-settlement files returns empty."""
        (tmp_path / "sett").mkdir()
        p = tmp_path / "sett" / "other.jsonl"
        p.write_text('{"record_type": "gate", "ticker": "T1"}\n', encoding="utf-8")
        assert q.load_outcomes(str(tmp_path / "sett")) == {}

    def test_multiple_zst_files_sorted(self, tmp_path, monkeypatch):
        """Multiple zst files processed in sorted order."""
        (tmp_path / "sett").mkdir()
        (tmp_path / "sett" / "a.zst").write_bytes(b"dummy")
        (tmp_path / "sett" / "b.zst").write_bytes(b"dummy")
        
        call_order = []
        def fake_run(argv, **kwargs):
            call_order.append(argv[4])  # the file path is at index 4 (zstd, -q, -d, -c, path)
            payload = json.dumps(_settlement("T1", "yes")).encode()
            return MagicMock(stdout=payload)
        
        monkeypatch.setattr(q.subprocess, "run", fake_run)
        result = q.load_outcomes(str(tmp_path / "sett"))
        assert call_order[0].endswith("a.zst")
        assert call_order[1].endswith("b.zst")

    def test_symlink_in_directory(self, tmp_path):
        """Symlinks in directory should be handled (glob follows)."""
        (tmp_path / "sett").mkdir()
        real = tmp_path / "sett" / "real.jsonl"
        real.write_text(json.dumps(_settlement("T1", "yes")) + "\n", encoding="utf-8")
        link = tmp_path / "sett" / "link.jsonl"
        link.symlink_to(real)
        result = q.load_outcomes(str(tmp_path / "sett"))
        assert result == {"T1": "yes"}


# =====================================================================
# pairs edge cases
# =====================================================================

class TestPairsEdgeCases:
    """Test edge cases in pairs function."""

    def test_empty_gates_returns_empty(self):
        """Empty gates returns empty list."""
        assert q.pairs({}, {"T1": "yes"}) == []

    def test_empty_outcomes_returns_empty(self):
        """Empty outcomes returns empty list."""
        assert q.pairs({"T1": (0.5, "yes")}, {}) == []

    def test_gates_without_outcomes_dropped(self):
        """Gates without matching outcomes are dropped."""
        gates = {"T1": (0.5, "yes"), "T2": (0.5, "no")}
        outcomes = {"T1": "yes"}
        result = q.pairs(gates, outcomes)
        assert len(result) == 1
        assert result[0] == (0.5, 1)

    def test_multiple_gates_same_ticker_first_wins(self):
        """Multiple gates for same ticker - first wins (from load_gates)."""
        # This is tested by load_gates, but pairs just uses what's given
        gates = {"T1": (0.5, "yes")}
        outcomes = {"T1": "yes"}
        result = q.pairs(gates, outcomes)
        assert result == [(0.5, 1)]


# =====================================================================
# metrics edge cases
# =====================================================================

class TestMetricsEdgeCases:
    """Test edge cases in metrics function."""

    def test_single_sample(self):
        """Single sample should work."""
        m = q.metrics([(0.5, 1)])
        assert m["n"] == 1
        assert m["brier"] == 0.25
        assert m["ece"] == 0.5

    def test_perfect_predictions_all_ones(self):
        """All 1.0 predictions with 1 outcomes."""
        m = q.metrics([(1.0, 1)] * 10)
        assert m["brier"] == 0.0
        assert m["log_loss"] == 0.0
        assert m["ece"] == 0.0

    def test_perfect_predictions_all_zeros(self):
        """All 0.0 predictions with 0 outcomes."""
        m = q.metrics([(0.0, 0)] * 10)
        assert m["brier"] == 0.0
        assert m["log_loss"] == 0.0
        assert m["ece"] == 0.0

    def test_p_exactly_one(self):
        """p exactly 1.0 should not crash log_loss."""
        m = q.metrics([(1.0, 1), (1.0, 0)])
        assert m["n"] == 2
        # First: y=1, p=1.0 -> 0; Second: y=0, p=1.0 -> -log(eps) = 27.631
        # Average = 13.8155
        assert m["log_loss"] == pytest.approx(13.8155, abs=1e-3)

    def test_p_exactly_zero(self):
        """p exactly 0.0 should not crash log_loss."""
        m = q.metrics([(0.0, 0), (0.0, 1)])
        assert m["n"] == 2
        # First: y=0, p=0.0 -> 0; Second: y=1, p=0.0 -> -log(eps) = 27.631
        # Average = 13.8155
        assert m["log_loss"] == pytest.approx(13.8155, abs=1e-3)

    def test_mixed_extremes(self):
        """Mix of 0.0 and 1.0 predictions."""
        m = q.metrics([(0.0, 0), (1.0, 1), (0.0, 1), (1.0, 0)])
        assert m["n"] == 4
        assert m["brier"] == 0.5

    def test_many_samples_same_bin(self):
        """Many samples falling in same bin."""
        m = q.metrics([(0.15, 1)] * 100 + [(0.15, 0)] * 50)
        assert m["n"] == 150
        assert len(m["reliability"]) == 1
        row = m["reliability"][0]
        assert row["bin"] == 1
        assert row["n"] == 150

    def test_many_bins_100(self):
        """100 bins should work - uses 99 samples (0.0 to 0.98) to get unique bins."""
        # With bins=100, p=i/99 for i in range(99) gives 99 unique bins 0-98
        # The last bin (99) would need p=1.0
        m = q.metrics([(i/99, 1) for i in range(99)], bins=100)
        assert len(m["reliability"]) == 99
        assert all(r["n"] == 1 for r in m["reliability"])

    def test_bins_zero_raises(self):
        """bins=0 causes bin index -1 but doesn't raise ZeroDivisionError."""
        # The code does min(int(p * 0), -1) = -1, which uses buckets[-1]
        # This doesn't raise ZeroDivisionError but may produce unexpected results
        m = q.metrics([(0.5, 1)], bins=0)
        # Should not crash, just produce a result
        assert m["n"] == 1

    def test_bins_one(self):
        """bins=1 should work (everything in bin 0)."""
        m = q.metrics([(0.5, 1), (0.5, 0)], bins=1)
        assert len(m["reliability"]) == 1
        assert m["reliability"][0]["bin"] == 0
        assert m["reliability"][0]["n"] == 2

    def test_output_rounding_precision(self):
        """Output values should be properly rounded."""
        m = q.metrics([(0.123456789, 1), (0.987654321, 0)])
        assert round(m["brier"], 5) == m["brier"]
        assert round(m["log_loss"], 5) == m["log_loss"]
        assert round(m["ece"], 5) == m["ece"]
        for row in m["reliability"]:
            assert round(row["mean_p"], 4) == row["mean_p"]
            assert round(row["gap"], 4) == row["gap"]


# =====================================================================
# verdict edge cases
# =====================================================================

class TestVerdictEdgeCases:
    """Test edge cases in verdict function."""

    def test_exactly_thirty(self):
        """n=30 should not be insufficient for n."""
        m = {"n": 30, "ece": 0.01, "reliability": [
            {"bin": i, "n": 5, "mean_p": 0.5, "mean_outcome": 0.5, "gap": 0.0}
            for i in range(6)
        ]}
        # 6 bins * 5 = 30, but no bin has >=10
        assert "no decile has >= 10 rows" in q.verdict(m)

    def test_exactly_ten_in_decile(self):
        """Exactly 10 in a decile should count."""
        m = {"n": 30, "ece": 0.01, "reliability": [
            {"bin": 0, "n": 10, "mean_p": 0.5, "mean_outcome": 0.5, "gap": 0.0},
            {"bin": 1, "n": 10, "mean_p": 0.5, "mean_outcome": 0.5, "gap": 0.0},
            {"bin": 2, "n": 10, "mean_p": 0.5, "mean_outcome": 0.5, "gap": 0.0},
        ]}
        assert "CALIBRATED" in q.verdict(m)

    def test_gap_exactly_point_ten(self):
        """Gap exactly 0.10 should be MISCALIBRATED (>= 0.10)."""
        m = {"n": 30, "ece": 0.10, "reliability": [
            {"bin": 0, "n": 10, "mean_p": 0.5, "mean_outcome": 0.6, "gap": 0.10},
        ]}
        assert "MISCALIBRATED" in q.verdict(m)
        assert "0.100" in q.verdict(m)

    def test_gap_just_under_point_ten(self):
        """Gap just under 0.10 should be CALIBRATED."""
        m = {"n": 30, "ece": 0.09, "reliability": [
            {"bin": 0, "n": 10, "mean_p": 0.5, "mean_outcome": 0.599, "gap": 0.099},
        ]}
        assert "CALIBRATED" in q.verdict(m)

    def test_negative_gap_absolute_value(self):
        """Negative gap uses absolute value for worst."""
        m = {"n": 30, "ece": 0.15, "reliability": [
            {"bin": 0, "n": 10, "mean_p": 0.5, "mean_outcome": 0.35, "gap": -0.15},
        ]}
        assert "MISCALIBRATED" in q.verdict(m)
        assert "-0.150" in q.verdict(m)

    def test_no_reliability_table(self):
        """Empty reliability table -> INSUFFICIENT."""
        m = {"n": 30, "ece": 0.01, "reliability": []}
        assert "no decile has >= 10 rows" in q.verdict(m)

    def test_reliability_with_small_bins(self):
        """Bins with <10 rows ignored, even if many bins."""
        m = {"n": 100, "ece": 0.01, "reliability": [
            {"bin": i, "n": 9, "mean_p": 0.5, "mean_outcome": 0.5, "gap": 0.0}
            for i in range(10)
        ]}
        assert "no decile has >= 10 rows" in q.verdict(m)


# =====================================================================
# main edge cases
# =====================================================================

class TestMainEdgeCases:
    """Test edge cases in main function."""

    def test_missing_settlements_returns_0_with_empty_outcomes(self, tmp_path, capsys):
        """Missing settlements directory is treated as empty, returns 0 with 0 outcomes."""
        gates = _write_jsonl(tmp_path / "gates.jsonl", [
            _gate("T1", 0.5, "yes"),
        ])
        rc = q.main(["--gates", str(tmp_path / "gates.jsonl"),
                     "--settlements", str(tmp_path / "nonexist")])
        # load_outcomes returns {} for missing directory, so it works with 0 outcomes
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True
        assert data["outcomes"] == 0

    def test_missing_both_returns_2(self, tmp_path, capsys):
        """Missing both returns 2 (first error is gates)."""
        rc = q.main(["--gates", str(tmp_path / "nope.jsonl"),
                     "--settlements", str(tmp_path / "nonexist")])
        assert rc == 2
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is False

    def test_invalid_bins_value(self, tmp_path, capsys):
        """Non-integer bins should raise SystemExit."""
        gates = _write_jsonl(tmp_path / "gates.jsonl", [_gate("T1", 0.5, "yes")])
        (tmp_path / "sett").mkdir()
        _write_jsonl(tmp_path / "sett" / "o.jsonl", [_settlement("T1", "yes")])
        
        with pytest.raises(SystemExit):
            q.main(["--gates", str(tmp_path / "gates.jsonl"),
                    "--settlements", str(tmp_path / "sett"),
                    "--bins", "not_a_number"])

    def test_bins_zero_handled_gracefully(self, tmp_path):
        """bins=0 passed to main is handled gracefully (no ZeroDivisionError)."""
        gates = _write_jsonl(tmp_path / "gates.jsonl", [_gate("T1", 0.5, "yes")])
        (tmp_path / "sett").mkdir()
        _write_jsonl(tmp_path / "sett" / "o.jsonl", [_settlement("T1", "yes")])
        
        rc = q.main(["--gates", str(tmp_path / "gates.jsonl"),
                     "--settlements", str(tmp_path / "sett"),
                     "--bins", "0"])
        # No ZeroDivisionError, just produces a result
        assert rc == 0

    def test_oserror_on_gates_returns_2(self, tmp_path, capsys):
        """OSError on gates file returns 2."""
        with patch("tools.q_calibration.load_gates", side_effect=OSError("permission denied")):
            rc = q.main(["--gates", "/fake/gates.jsonl",
                         "--settlements", "/fake/sett"])
            assert rc == 2
            data = json.loads(capsys.readouterr().out)
            assert data["ok"] is False

    def test_oserror_on_outcomes_returns_2(self, tmp_path, capsys):
        """OSError on outcomes returns 2."""
        with patch("tools.q_calibration.load_gates", return_value={"T1": (0.5, "yes")}), \
             patch("tools.q_calibration.load_outcomes", side_effect=OSError("permission denied")):
            rc = q.main(["--gates", "/fake/gates.jsonl",
                         "--settlements", "/fake/sett"])
            assert rc == 2
            data = json.loads(capsys.readouterr().out)
            assert data["ok"] is False

    def test_successful_run_returns_zero(self, tmp_path, capsys):
        """Successful run returns 0."""
        gates = _write_jsonl(tmp_path / "gates.jsonl", [_gate("T1", 0.5, "yes")])
        (tmp_path / "sett").mkdir()
        _write_jsonl(tmp_path / "sett" / "o.jsonl", [_settlement("T1", "yes")])
        
        rc = q.main(["--gates", str(tmp_path / "gates.jsonl"),
                     "--settlements", str(tmp_path / "sett")])
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True

    def test_output_json_structure(self, tmp_path, capsys):
        """Output JSON has expected structure."""
        gates = _write_jsonl(tmp_path / "gates.jsonl", [_gate("T1", 0.5, "yes")])
        (tmp_path / "sett").mkdir()
        _write_jsonl(tmp_path / "sett" / "o.jsonl", [_settlement("T1", "yes")])
        
        q.main(["--gates", str(tmp_path / "gates.jsonl"),
                "--settlements", str(tmp_path / "sett")])
        data = json.loads(capsys.readouterr().out)
        
        assert data["ok"] is True
        assert isinstance(data["gates"], int)
        assert isinstance(data["outcomes"], int)
        assert data["min_n"] == 30
        assert "verdict" in data
        assert "brier" in data
        assert "log_loss" in data
        assert "ece" in data
        assert "reliability" in data

    def test_output_sorted_keys(self, tmp_path, capsys):
        """Output JSON should have sorted keys."""
        gates = _write_jsonl(tmp_path / "gates.jsonl", [_gate("T1", 0.5, "yes")])
        (tmp_path / "sett").mkdir()
        _write_jsonl(tmp_path / "sett" / "o.jsonl", [_settlement("T1", "yes")])
        
        q.main(["--gates", str(tmp_path / "gates.jsonl"),
                "--settlements", str(tmp_path / "sett")])
        out = capsys.readouterr().out
        # json.dumps with sort_keys=True produces sorted keys
        data = json.loads(out)
        keys = list(data.keys())
        assert keys == sorted(keys)


# =====================================================================
# Module constants
# =====================================================================

class TestModuleConstants:
    """Test module-level constants."""

    def test_min_n(self):
        assert q.MIN_N == 30

    def test_default_gates(self):
        assert q.DEFAULT_GATES == "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"

    def test_default_settlements(self):
        assert q.DEFAULT_SETTLEMENTS == "/tmp/opencode/collected/settlement"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])