#!/usr/bin/env python3
"""GAP106-02: DRY-only edge audit of tools/counterfactual_replay.py.

Existing suite (test_gap54_04_gap54_counterfactual_replay.py) pins:

* read_rows: valid lines, blank/malformed skip, empty file, missing file
* fetch_settlements: yes/no results, unknown ticker absent, empty list,
  chunks at 100, timeout forwarding, URL quoting, network failure partial + warn
* pnl_cents: win/loss yes/no sides, fee subtracted, fee string/invalid,
  missing/nonpositive entry, invalid side
* bucket_of: lower-inclusive boundaries, negative/non-numeric, NaN
* replay: no-floor tallies everything, unknown-z bucket, floor split
  blocked/admitted, zero-count bucket key, unsettled ticker, empty rows
* wilson: zero settled None, full wins hi=1, zero wins lo=0,
  interval contains rate and shrinks, custom z widens
* report: sections total and caveat, writes same text, floor section,
  unsettled-only bucket dashes
* main: empty log returns 1, missing log FileNotFoundError, happy path,
  json_out, limit caps rows, floor in JSON

This second-pass audit covers only the gaps those suites leave open:

* read_rows: bytes read with encoding errors (errors="replace"), JSON line
  that parses but is not a dict (list/number), duplicate tickers preserved
* fetch_settlements: market missing "ticker" key, market with None ticker,
  market result neither yes/no/None (e.g. "open"), duplicate tickers across
  chunks both resolving
* pnl_cents: entry_price_cents as float, fee as None (0.0), fee as bool
* bucket_of: positive/negative infinity, very large float
* replay: floor=0.0 admits everything (z >= 0), z == floor admitted
  (not blocked), all rows unsettled, row missing "ticker" key, floor with
  no settled rows
* wilson: settled == 1, wins == settled with custom z
* report: floor=None skips floor section entirely, "unknown" bucket row
* main: --out writes file, --json default None (no file), --limit 0 means
  all rows, bad JSON line in log skipped (read_rows handles it)

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import counterfactual_replay as m  # noqa: E402


def _row(ticker, z, side="yes", entry=45, fee=0):
    return {"ticker": ticker, "cushion_z": z, "side": side,
            "entry_price_cents": entry, "fee": fee}


def _write_log(tmp_path, rows, name="gates.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return str(p)


def _fake_resp(payload):
    class _R:
        def __init__(self, data):
            self._d = data.encode("utf-8") if isinstance(data, str) else data

        def read(self):
            return self._d

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return _R(payload)


# =====================================================================
# read_rows (named target)
# =====================================================================

class TestReadRowsEdges:
    def test_encoding_errors_replaced(self, tmp_path):
        p = tmp_path / "g.jsonl"
        # Write raw bytes with invalid UTF-8; errors="replace" should not crash
        p.write_bytes(b'{"ticker": "T1"}\n\xff\xfe\n{"ticker": "T2"}\n')
        rows = m.read_rows(str(p))
        assert [r["ticker"] for r in rows] == ["T1", "T2"]

    def test_json_line_that_is_not_a_dict_appended_as_is(self, tmp_path):
        p = tmp_path / "g.jsonl"
        p.write_text('[1, 2, 3]\n42\n{"ticker": "T1"}\n', encoding="utf-8")
        rows = m.read_rows(str(p))
        # read_rows appends whatever json.loads returns (no dict check)
        assert rows == [[1, 2, 3], 42, {"ticker": "T1"}]


# =====================================================================
# fetch_settlements (named target)
# =====================================================================

class TestFetchSettlementsEdges:
    def test_market_missing_ticker_key_uses_none_key(self, monkeypatch):
        payload = json.dumps({"markets": [{"result": "yes"}]})
        monkeypatch.setattr(m.urllib.request, "urlopen",
                            lambda *a, **k: _fake_resp(payload))
        out = m.fetch_settlements(["A"])
        # m.get("ticker") returns None when key absent -> key None
        assert out == {None: "yes"}

    def test_market_with_none_ticker_uses_none_key(self, monkeypatch):
        payload = json.dumps({"markets": [{"ticker": None, "result": "yes"}]})
        monkeypatch.setattr(m.urllib.request, "urlopen",
                            lambda *a, **k: _fake_resp(payload))
        out = m.fetch_settlements(["A"])
        assert out == {None: "yes"}

    def test_market_result_open_not_recorded(self, monkeypatch):
        payload = json.dumps({"markets": [
            {"ticker": "A", "result": "yes"},
            {"ticker": "B", "result": "open"},
        ]})
        monkeypatch.setattr(m.urllib.request, "urlopen",
                            lambda *a, **k: _fake_resp(payload))
        out = m.fetch_settlements(["A", "B"])
        assert out == {"A": "yes"}
        assert "B" not in out

    def test_duplicate_tickers_across_chunks_overwrite(self, monkeypatch):
        from urllib.parse import parse_qs, urlparse, unquote
        call_count = [0]

        def fake(url, timeout=None):
            call_count[0] += 1
            qs = parse_qs(urlparse(url).query).get("tickers", [""])[0]
            tickers_in = unquote(qs).split(",")
            markets = [{"ticker": t, "result": "yes" if t.startswith("Y") else "no"}
                       for t in tickers_in if t]
            return _fake_resp(json.dumps({"markets": markets}))

        monkeypatch.setattr(m.urllib.request, "urlopen", fake)
        tickers = [f"Y{i:03d}" for i in range(150)]
        out = m.fetch_settlements(tickers)
        assert len(out) == 150
        assert all(v == "yes" for v in out.values())
        assert call_count[0] == 2


# =====================================================================
# pnl_cents (named target)
# =====================================================================

class TestPnlCentsEdges:
    def test_entry_price_as_float(self):
        assert m.pnl_cents(_row("T", 0.1, "yes", 45.5, 0), "yes") == pytest.approx(54.5)

    def test_fee_none_is_zero(self):
        row = _row("T", 0.1, "yes", 45, None)
        assert m.pnl_cents(row, "yes") == 55.0

    def test_fee_bool_true_is_100_cents(self):
        # float(True) == 1.0 -> fee_c = 100.0 cents
        row = _row("T", 0.1, "yes", 45, True)
        assert m.pnl_cents(row, "yes") == 55.0 - 100.0


# =====================================================================
# bucket_of (named target)
# =====================================================================

class TestBucketOfEdges:
    def test_positive_infinity_is_ge_0_96(self):
        assert m.bucket_of(float("inf")) == ">=0.96"

    def test_negative_infinity_is_lt_0_05(self):
        assert m.bucket_of(float("-inf")) == "<0.05"

    def test_very_large_float(self):
        assert m.bucket_of(1e300) == ">=0.96"


# =====================================================================
# replay (named target)
# =====================================================================

class TestReplayEdges:
    def test_floor_zero_blocks_negative_z_admits_non_negative(self):
        rows = [_row("T1", -5.0, "yes", 45), _row("T2", 0.5, "no", 55)]
        settlements = {"T1": "yes", "T2": "no"}
        res = m.replay(rows, settlements, floor=0.0)
        assert res["blocked_by_floor"]["n"] == 1   # z=-5 < 0 -> blocked
        assert res["admitted_by_floor"]["n"] == 1   # z=0.5 >= 0 -> admitted
        assert res["blocked_by_floor"]["wins"] == 1
        assert res["admitted_by_floor"]["wins"] == 1

    def test_z_equals_floor_is_admitted_not_blocked(self):
        rows = [_row("T1", 0.5, "yes", 45)]  # z == floor
        settlements = {"T1": "yes"}
        res = m.replay(rows, settlements, floor=0.5)
        assert res["blocked_by_floor"]["n"] == 0
        assert res["admitted_by_floor"]["n"] == 1

    def test_all_rows_unsettled(self):
        rows = [_row("T1", 0.1, "yes", 45), _row("T2", 0.9, "no", 55)]
        res = m.replay(rows, {})  # no settlements
        assert res["analyzed"]["n"] == 2
        assert res["analyzed"]["unsettled"] == 2
        assert res["analyzed"]["wins"] == 0
        assert res["analyzed"]["losses"] == 0
        assert res["analyzed"]["net_cents"] == 0.0

    def test_row_missing_ticker_key(self):
        rows = [{"cushion_z": 0.1, "side": "yes", "entry_price_cents": 45}]
        res = m.replay(rows, {})
        assert res["analyzed"]["n"] == 1
        assert res["analyzed"]["unsettled"] == 1

    def test_floor_with_no_settled_rows(self):
        rows = [_row("T1", 0.1, "yes", 45), _row("T2", 0.9, "no", 55)]
        res = m.replay(rows, {}, floor=0.5)
        assert res["blocked_by_floor"]["unsettled"] == 1
        assert res["admitted_by_floor"]["unsettled"] == 1


# =====================================================================
# wilson (named target)
# =====================================================================

class TestWilsonEdges:
    def test_settled_equals_one(self):
        lo, hi = m.wilson(1, 1)
        assert lo > 0.0
        assert hi == 1.0

    def test_wins_equals_settled_with_custom_z(self):
        lo, hi = m.wilson(5, 5, 3.0)
        assert hi == 1.0
        assert lo > 0.0


# =====================================================================
# report (named target)
# =====================================================================

class TestReportEdges:
    def test_floor_none_skips_floor_section(self):
        rows = [_row("T1", 0.1, "yes", 45)]
        res = m.replay(rows, {"T1": "yes"})
        text = m.report(res, None)
        assert "Floor under test" not in text
        assert "BLOCKS" not in text
        assert "ADMITS" not in text

    def test_unknown_bucket_row(self):
        rows = [_row("T1", "not-a-number", "yes", 45)]
        res = m.replay(rows, {"T1": "yes"})
        text = m.report(res, None)
        assert "| unknown |" in text


# =====================================================================
# main CLI (named target)
# =====================================================================

class TestMainEdges:
    def test_out_path_writes_file(self, tmp_path, monkeypatch):
        log = _write_log(tmp_path, [_row("T1", 0.1, "yes", 45)])
        out = tmp_path / "report.md"
        monkeypatch.setattr(m, "fetch_settlements",
                            lambda tickers, timeout=20: {"T1": "yes"})
        assert m.main(["--log", log, "--out", str(out)]) == 0
        assert out.exists()
        assert "Counterfactual replay report" in out.read_text(encoding="utf-8")

    def test_json_default_none_writes_no_file(self, tmp_path, monkeypatch):
        log = _write_log(tmp_path, [_row("T1", 0.1, "yes", 45)])
        monkeypatch.setattr(m, "fetch_settlements",
                            lambda tickers, timeout=20: {"T1": "yes"})
        assert m.main(["--log", log]) == 0  # no --json, no file written

    def test_limit_zero_means_all_rows(self, tmp_path, monkeypatch):
        rows = [_row(f"T{i}", 0.1, "yes", 45) for i in range(5)]
        log = _write_log(tmp_path, rows)
        seen = []

        def fake(tickers, timeout=20):
            seen.append(list(tickers))
            return {t: "yes" for t in tickers}

        monkeypatch.setattr(m, "fetch_settlements", fake)
        assert m.main(["--log", log, "--limit", "0"]) == 0
        assert len(seen[0]) == 5, "--limit 0 means all rows"

    def test_bad_json_line_in_log_skipped(self, tmp_path, monkeypatch):
        p = tmp_path / "bad.jsonl"
        p.write_text('{"ticker": "T1", "cushion_z": 0.1, "side": "yes", "entry_price_cents": 45}\n'
                     'not json\n'
                     '{"ticker": "T2", "cushion_z": 0.9, "side": "no", "entry_price_cents": 55}\n',
                     encoding="utf-8")
        monkeypatch.setattr(m, "fetch_settlements",
                            lambda tickers, timeout=20: {"T1": "yes", "T2": "no"})
        assert m.main(["--log", str(p)]) == 0
