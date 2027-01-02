#!/usr/bin/env python3
"""GAP105-20 second-pass audit: scripts/ratelimit_tokens.py output/edge coverage.

Existing suites (gap38-15, gap39-14, gap40-13, gap41-11, gap42-11, gap43-11)
pin the primary helper surface: _load parsing/skip/sort, _peak_tokens_per_s
sliding window incl. its exclusive boundary, _bucket_levels replay incl.
refill cap / negative refill clamp, _percentile_nearest_rank basic cases,
_latency_by_path grouping/429/slow/cache-hit/non-numeric, the tier constants,
and main() exit codes with a single pid and one window flag.

This file fills only the gaps the existing suites leave open (verified by
grep across every tests/test_gap*_ratelimit*.py):

  * main() per-bucket "no rows" branch for a bucket that never appears
  * main() "burst NEVER spent" (min_level == burst) vs "burst WAS spent"
    (min_level < burst) branches, including spent-but-not-exhausted (600
    cost against a 600 burst: min_level 0, 0 negatives)
  * main() X-RateLimit-Remaining min/max/n line, including the int-only
    filter (a JSON float such as 50.0 is excluded) and the int-only cost_src count
  * main() multi-pid ledger -> one report block per pid, sorted
  * main() OVERALL peak including rows in a non-standard bucket that get
    their own "no rows" lines for read/write
  * _peak_tokens_per_s window=0 boundary (falls back to the max single-row
    cost) and duplicate timestamps summed inside the window
  * _percentile_nearest_rank q=0 / q=1 endpoints and an all-None value list
  * _load CRLF line endings; a valid-JSON non-object row (schema is not
    validated: _load raises AttributeError, pinned as the documented
    limitation rather than a silent skip)
  * _latency_by_path missing method/path key "? ?" and main()'s "-"
    p95/p99 formatting when a path has no numeric latency

Pure/mocked fixtures: temp JSONL ledgers and argv patching only. No live
network, keys, or services; DRY-only; no production source edits.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import scripts.ratelimit_tokens as rt


def _row(ts, cost=1.0, bucket="read", status=200, method="GET",
         path="/v2/markets", cache_hit=False, cost_src="default", pid=1,
         remaining=None, latency_ms=None):
    r = {
        "ts": ts,
        "cost": cost,
        "bucket": bucket,
        "status": status,
        "method": method,
        "path": path,
        "cache_hit": cache_hit,
        "cost_src": cost_src,
        "pid": pid,
    }
    if remaining is not None:
        r["remaining"] = remaining
    if latency_ms is not None:
        r["latency_ms"] = latency_ms
    return r


def _ledger(tmp_path, rows, name="ledger.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


class TestMainOutputBranches:
    def test_bucket_with_no_rows_prints_no_rows(self, tmp_path, monkeypatch, capsys):
        """A bucket that never appears prints '[bucket] no rows' instead of a
        peak/bucket-replay block."""
        rows = [_row(0.0, cost=5.0, bucket="write")]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "[read] no rows" in out
        assert "[write] rows=1" in out

    def test_burst_never_spent_stays_full(self, tmp_path, monkeypatch, capsys):
        """Zero-cost (cache-hit) rows never draw the bucket down, so the
        report takes the 'burst NEVER spent' branch and prints no top-path
        list."""
        rows = [
            _row(0.0, cost=0.0, bucket="read", cache_hit=True),
            _row(1.0, cost=0.0, bucket="read", cache_hit=True),
        ]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "burst NEVER spent: bucket stayed full" in out
        assert "burst WAS spent" not in out
        assert "Top paths by tokens" not in out

    def test_burst_was_spent_but_not_exhausted(self, tmp_path, monkeypatch, capsys):
        """A single 600-token read against the 600 burst spends the burst
        (min_level 0 < burst) but never goes negative: the two branches are
        distinct and both are pinned."""
        rows = [_row(0.0, cost=600.0, bucket="read")]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "burst WAS spent (bucket drew below full)" in out
        assert "negative_events=0" in out
        assert "never exhausted" in out
        assert "Top paths by tokens" in out
        assert "600 tok" in out
        assert "1 reqs" in out
        assert "/v2/markets" in out

    def test_remaining_min_max_line_int_only_filter(self, tmp_path, monkeypatch, capsys):
        """The X-RateLimit-Remaining line counts int values only: a JSON
        50.0 float is skipped, so n=2 and min/max come from the ints
        (10 and 30) and not from the float."""
        rows = [
            _row(0.0, remaining=30),
            _row(1.0, remaining=10),
            _row(2.0, remaining=50.0),
            _row(3.0, remaining=None),
        ]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "min=10 max=30 (n=2)" in out

    def test_header_vs_default_cost_counts(self, tmp_path, monkeypatch, capsys):
        """The cost-source tally separates X-RateLimit-Cost header rows from
        documented-default rows (and prints the grammar verbatim)."""
        rows = [
            _row(0.0, cost_src="header"),
            _row(1.0, cost_src="default"),
            _row(2.0),
        ]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "cost from X-RateLimit-Cost header: 1 rows; documented default: 2 rows" in out

    def test_multiple_pids_emit_sorted_blocks(self, tmp_path, monkeypatch, capsys):
        """A multi-pid ledger yields one block per pid in ascending order,
        each with its own peak line."""
        rows = [
            _row(0.0, cost=10.0, pid=1),
            _row(1.0, cost=400.0, pid=2),
        ]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert out.count("pid=") == 2
        assert out.index("pid=1") < out.index("pid=2")
        assert "PEAK 10.0" in out
        assert "PEAK 400.0" in out

    def test_overall_peak_includes_non_standard_bucket(self, tmp_path, monkeypatch, capsys):
        """A row in an unlisted bucket still counts in OVERALL peak, while
        read/write each print 'no rows'."""
        rows = [_row(0.0, cost=500.0, bucket="other")]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "OVERALL peak 500.0 tokens/s" in out
        assert "[read] no rows" in out
        assert "[write] no rows" in out

    def test_latency_table_dash_when_no_numeric_latency(self, tmp_path, monkeypatch, capsys):
        """A path with a served row but no numeric latency prints '-' for
        p95/p99 rather than crashing or printing 0."""
        rows = [_row(0.0, status=200, latency_ms=None, path="/v2/order/books")]
        monkeypatch.setattr(sys, "argv", ["ratelimit_tokens.py", str(_ledger(tmp_path, rows))])
        assert rt.main() == 0
        out = capsys.readouterr().out
        assert "/v2/order/books" in out
        assert "n | 429" in out
        # the latency row prints '-' in both percentile columns
        line = [ln for ln in out.splitlines() if "/v2/order/books" in ln][0]
        assert "-" in line.split("|")[-2] and "-" in line.split("|")[-1]


class TestPeakAndPercentileBoundaries:
    def test_peak_window_zero_equals_max_single_row_cost(self):
        """window=0 degenerates to the largest single-row cost (each window
        holds at most one distinct timestamp)."""
        rows = [
            {"ts": 0.0, "cost": 30.0},
            {"ts": 1.0, "cost": 20.0},
            {"ts": 2.0, "cost": 45.0},
        ]
        assert rt._peak_tokens_per_s(rows, 0.0) == 45.0

    def test_peak_duplicate_timestamps_summed(self):
        """Rows sharing a timestamp both count inside the window."""
        rows = [{"ts": 0.0, "cost": 5.0}, {"ts": 0.0, "cost": 5.0}]
        assert rt._peak_tokens_per_s(rows, 1.0) == 10.0

    def test_percentile_nearest_rank_q0_and_q1(self):
        """Nearest-rank endpoints: q=0 is the min, q=1 is the max."""
        vals = [10.0, 20.0, 30.0]
        assert rt._percentile_nearest_rank(vals, 0.0) == 10.0
        assert rt._percentile_nearest_rank(vals, 1.0) == 30.0

    def test_percentile_all_none_returns_none(self):
        """An all-None value list ranks nothing and returns None."""
        assert rt._percentile_nearest_rank([None, None], 0.95) is None


class TestLoadShapeEdges:
    def test_load_crlf_line_endings(self, tmp_path):
        """CRLF line endings parse as cleanly as LF (line.strip removes \\r)."""
        p = tmp_path / "crlf.jsonl"
        p.write_bytes(
            b'{"ts": 0.0, "cost": 1.0, "bucket": "read"}\r\n'
            b'{"ts": 1.0, "cost": 2.0, "bucket": "read"}\r\n'
        )
        rows = rt._load(str(p))
        assert len(rows) == 2
        assert [r["cost"] for r in rows] == [1.0, 2.0]

    def test_load_non_object_json_row_raises_attributeerror(self, tmp_path):
        """A valid-JSON non-object row (e.g. a JSON array) is not schema
        validated: the ts sort key raises AttributeError. Pinned as the
        documented limitation - _load does not reject or skip it."""
        p = tmp_path / "bad_shape.jsonl"
        p.write_text('{"ts": 0.0, "cost": 1.0}\n[]\n', encoding="utf-8")
        with pytest.raises(AttributeError):
            rt._load(str(p))


class TestLatencyPathDefaults:
    def test_missing_method_and_path_use_question_marks(self):
        """Rows lacking method/path key under '?' placeholders so they still
        aggregate instead of KeyError."""
        rows = [{"ts": 0.0, "cost": 1.0, "status": 200, "latency_ms": 5.0}]
        out = rt._latency_by_path(rows)
        assert "? ?" in out
        assert out["? ?"]["n"] == 1
        assert out["? ?"]["lat"] == [5.0]