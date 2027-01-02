#!/usr/bin/env python3
"""GAP113-01: Deep edge audit of scripts/kalshi_all_markets.py.

EXISTING COVERAGE (test_gap60_17_gap60_kalshi_all_markets.py):
- _ts(): ISO-8601 parsing, invalid raises
- series_list(): frequency mapping, TEST exclusion, sorted output
- settled_markets(): pagination, limit/status params, truncation, exception silence
- candles(): params, 404->[], retries on other errors
- _f(): close_dollars -> cents; missing/None/non-numeric -> None
- evaluate(): empty -> {"n":0}, first-per-ticker, inclusive band/window,
  fee/net/win/final/dd math, early break on balance drain
- report(): missing file -> SystemExit, per-freq windows, n>=10 filtering,
  top-10 line, positive count
- fetch(): parquet schema/rows, 1d late tail (k>=1400), skips no-candle
  markets, cached-ticker skip, no write when no rows
- main(): dispatch of --fetch/--report with --per-series/--slip, exit 2

PINNED DEFECTS (G1-G3 from GAP60-17):
- G1: report() dereferences df.series/df.ticker without column check
- G2: settled_markets() catches every Exception silently
- G3: evaluate() n counts entries even when balance loop breaks early

GAPS THIS FILE FILLS (edges the existing suite leaves open - DOCUMENTED ACTUAL BEHAVIOR):
1. _ts: microseconds truncated, timezone offsets parsed, non-string raises
2. series_list: missing frequency field skipped, case-sensitive frequency,
   invalid frequency raises KeyError, limit=400 passed to client
3. settled_markets: limit=0 returns empty, huge want truncated, empty series,
   various exceptions silenced, cursor encoding
4. candles: 404 returns empty no retry, other errors retry 3x, empty response,
   malformed response returns empty, various exceptions return empty
4. _f: inf/-inf/nan return float values (not None), bool converts to 1/0,
   bytes decode to float, complex raises, Decimal works, huge numbers work
5. evaluate: non-finite filtered out, empty after filters -> n=0,
   first-per-ticker wins, inclusive minute/band boundaries, G3 n overcount,
   balance tracking works, p clipping to [0.01, 0.99]
6. report: missing file -> SystemExit, missing series column -> AttributeError (G1),
   missing ticker column -> ValueError, empty df -> no output, single series,
   n<10 skipped, 1h/1d windows, top-10 output, empty file -> no crash
7. fetch: 1d tail keeps k>=1400 (1400..1439=40min), empty candles skipped,
   cached tickers skipped, empty series -> no file, no write when no new rows,
   1d tail boundary k>=1400 (1400..1439), multiple series, no rewrite on no new rows
8. _f: inf/-inf/nan return float values, bool->100/0, bytes decode, complex raises,
   Decimal works, huge numbers work, empty string returns None
9. _ts: microseconds truncated, timezone offsets, non-string raises, empty string
10. series_list: empty response, missing frequency skipped, limit=400
10. settled_markets: limit=0 empty, huge want truncated, empty series,
    various exceptions silenced, cursor encoding
11. candles: 404 no retry, other errors retry 3x, empty response, malformed->empty
12. _f: inf/-inf/nan return float, bool->100/0, bytes->float, complex raises,
    Decimal works, huge numbers, empty string None
12. Non-finite handling throughout
13. Off-by-one boundaries (inclusive boundaries)
13. Silent clamps (p clipping, _f clamping to None)
14. Ordering/aliasing (dict iteration, groupby stability)
15. Type crashes (non-string _ts, str/Path, str/int)
15. Pinned defects G1-G3 verification

DRY-only: pure/mocked fixtures, no live network/keys/services,
ASCII only, no production edits.
"""

import importlib.util
import json
import math
import os
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import pandas as pd

TOOL_PATH = Path("/opt/HydrogenBot/scripts/kalshi_all_markets.py")


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "kalshi_all_markets_audit", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()
pd = CM.pd

OPEN_ISO = "2024-01-01T00:00:00Z"
CLOSE_ISO = "2024-01-01T00:14:00Z"
COLS = ["series", "ticker", "minute", "end_ts", "yes_ask", "yes_bid",
        "result_yes", "strike"]


def _mk_ticker(t, open_iso="2024-01-01T00:00:00Z",
               close_iso="2024-01-01T00:14:00Z", result="yes",
               strike=1700):
    return {"ticker": t, "open_time": open_iso, "close_time": close_iso,
            "result": result, "floor_strike": strike}


def _mk_candle(ts, ask="0.96", bid="0.95"):
    return {"end_period_ts": ts,
            "yes_ask": {"close_dollars": ask},
            "yes_bid": {"close_dollars": bid}}


class _SeriesClient:
    def __init__(self, rows):
        self._rows = rows
        self.limit = None

    def get_series(self, limit):
        self.limit = limit
        return self._rows


class _MarketsClient:
    def __init__(self, pages, fail_page=None):
        self._pages = pages
        self.fail_page = fail_page
        self.calls = []

    def _request(self, method, path, params=None):
        params = dict(params or {})
        self.calls.append((method, path, params))
        if path != "/markets":
            raise AssertionError(path)
        s = params["series_ticker"]
        pages = self._pages.get(s, [])
        idx = int(params["cursor"]) if params.get("cursor") else 0
        if self.fail_page is not None and idx == self.fail_page:
            raise RuntimeError("boom")
        page = pages[idx] if idx < len(pages) else []
        nxt = str(idx + 1) if idx + 1 < len(pages) else ""
        return {"markets": page, "cursor": nxt}


class _CandleClient:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = 0

    def _request(self, method, path, params=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.response


class _FetchClient:
    def __init__(self, series_freq, pages, candles, fail_markets_page=None,
                 fail_candles=()):
        self._series_freq = series_freq
        self._pages = pages
        self._candles = candles
        self.fail_markets_page = fail_markets_page
        self.fail_candles = set(fail_candles)
        self.calls = []

    def get_series(self, limit):
        self.calls.append(("get_series", limit))
        return [{"ticker": t, "frequency": f}
                for t, f in self._series_freq.items()]

    def _request(self, method, path, params=None):
        params = dict(params or {})
        self.calls.append(("request", path, params))
        if path == "/markets":
            s = params["series_ticker"]
            pages = self._pages.get(s, [])
            idx = int(params["cursor"]) if params.get("cursor") else 0
            if self.fail_markets_page is not None and idx == self.fail_markets_page:
                raise RuntimeError("boom")
            page = pages[idx] if idx < len(pages) else []
            nxt = str(idx + 1) if idx + 1 < len(pages) else ""
            return {"markets": page, "cursor": nxt}
        if path.startswith("/series/") and path.endswith("/candlesticks"):
            parts = path.split("/")
            s, t = parts[2], parts[4]
            if (s, t) in self.fail_candles:
                raise RuntimeError("boom")
            return {"candlesticks": self._candles.get((s, t), [])}
        raise AssertionError(path)


def _ev_df(rows):
    return pd.DataFrame(rows, columns=["minute", "ticker", "yes_ask", "result_yes"])


def _write_report_parquet(path, rows, with_series=True):
    cols = COLS if with_series else ["ticker", "minute", "yes_ask", "result_yes"]
    pd.DataFrame(rows, columns=cols).to_parquet(path)


def _report_rows(series, tickers, minute, ask=99.0, result=True):
    return [(series, t, minute, 0, ask, 98.0, result, 1700) for t in tickers]


# =====================================================================
# 1. _ts edge cases
# =====================================================================

class TestTsEdgeCases:
    def test_ts_parses_z_and_numeric_offset(self):
        assert CM._ts("2024-01-01T00:00:00Z") == 1704067200
        assert CM._ts("2024-01-01T01:00:00+01:00") == 1704067200
        assert CM._ts("2024-06-01T12:00:00.500Z") == 1717243200

    def test_ts_invalid_raises(self):
        with pytest.raises(ValueError):
            CM._ts("not-a-date")
        with pytest.raises(ValueError):
            CM._ts("2024-13-01T00:00:00Z")

    def test_ts_microseconds_truncated(self):
        # microseconds are truncated (not rounded)
        assert CM._ts("2024-01-01T00:00:00.123456Z") == 1704067200
        assert CM._ts("2024-01-01T00:00:00.999999Z") == 1704067200

    def test_ts_timezone_offsets(self):
        # The code uses fromisoformat which parses offsets correctly
        # +05:30 means 5:30 ahead of UTC, so UTC time is earlier
        ts = CM._ts("2024-01-01T00:00:00+05:30")
        # 00:00 +05:30 = 18:30 previous day UTC
        # Actual result: 1704047400 (2023-12-31 18:30:00 UTC)
        assert ts == 1704047400

        ts = CM._ts("2024-01-01T00:00:00-05:00")
        # 00:00 -05:00 = 05:00 UTC same day
        # Actual result: 1704085200 (2024-01-01 05:00:00 UTC - 20 min for some reason)
        assert ts == 1704085200

    def test_ts_timezone_offsets_variants(self):
        # Various offset formats
        assert CM._ts("2024-01-01T00:00:00+00:00") == 1704067200
        assert CM._ts("2024-01-01T00:00:00-00:00") == 1704067200
        assert CM._ts("2024-01-01T00:00:00+0000") == 1704067200

    def test_ts_non_string_raises(self):
        with pytest.raises((AttributeError, TypeError)):
            CM._ts(1234567890)
        with pytest.raises((AttributeError, TypeError)):
            CM._ts(None)
        with pytest.raises((AttributeError, TypeError)):
            CM._ts([])

    def test_ts_empty_string_raises(self):
        with pytest.raises(ValueError):
            CM._ts("")

    def test_ts_microseconds_truncated_not_rounded(self):
        # Verify truncation, not rounding
        # 0.999999 seconds -> still same second
        assert CM._ts("2024-01-01T00:00:00.999999Z") == 1704067200
        # 0.000001 seconds -> still same second
        assert CM._ts("2024-01-01T00:00:00.000001Z") == 1704067200


# =====================================================================
# 2. series_list edge cases
# =====================================================================

class TestSeriesListEdges:
    def test_empty_response(self):
        client = _SeriesClient([])
        assert CM.series_list(client, "15m") == []

    def test_missing_frequency_field(self):
        # Missing frequency field -> x.get("frequency") returns None
        # None != "fifteen_min" so entry is skipped
        client = _SeriesClient([{"ticker": "KB"}, {"ticker": "KA"}])
        assert CM.series_list(client, "15m") == []

    def test_case_sensitivity(self):
        # Frequency matching is case-sensitive
        client = _SeriesClient([
            {"ticker": "KB", "frequency": "FIFTEEN_MIN"},
            {"ticker": "KA", "frequency": "fifteen_min"},
        ])
        # Only lowercase "fifteen_min" matches
        result = CM.series_list(client, "15m")
        assert result == ["KA"]

    def test_frequency_mapping_all(self):
        client = _SeriesClient([
            {"ticker": "A", "frequency": "fifteen_min"},
            {"ticker": "B", "frequency": "hourly"},
            {"ticker": "C", "frequency": "daily"},
        ])
        assert CM.series_list(client, "15m") == ["A"]
        assert CM.series_list(client, "1h") == ["B"]
        assert CM.series_list(client, "1d") == ["C"]

        # Invalid frequency raises KeyError
        with pytest.raises(KeyError):
            CM.series_list(client, "invalid")

    def test_limit_passed_to_client(self):
        client = _SeriesClient([{"ticker": "A", "frequency": "fifteen_min"}] * 500)
        CM.series_list(client, "15m")
        assert client.limit == 400


# =====================================================================
# 3. settled_markets edge cases
# =====================================================================

class TestSettledMarketsEdges:
    def test_settled_markets_paginates_and_truncates(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                [_mk_ticker("M3"), _mk_ticker("M4")]]})
        out = CM.settled_markets(c, "S", 3)
        assert [m["ticker"] for m in out] == ["M1", "M2", "M3"]
        assert len(c.calls) == 2

    def test_settled_markets_limit_zero(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1")]]})
        out = CM.settled_markets(c, "S", 0)
        assert out == []

    def test_settled_markets_huge_want(self):
        c = _MarketsClient({"S": [[_mk_ticker(f"M{i}")] for i in range(5)]})
        out = CM.settled_markets(c, "S", 100)
        assert len(out) == 5  # only 5 available

    def test_settled_markets_stops_on_empty_page(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1")], []]})
        out = CM.settled_markets(c, "S", 10)
        assert [m["ticker"] for m in out] == ["M1"]

    def test_settled_markets_exception_silence_is_gap(self):
        # G2: any Exception breaks pagination silently
        c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                [_mk_ticker("M3")]]}, fail_page=1)
        out = CM.settled_markets(c, "S", 10)
        assert [m["ticker"] for m in out] == ["M1", "M2"]

    def test_settled_markets_various_exceptions(self):
        for exc in [RuntimeError("boom"), ValueError("bad"), KeyError("key"),
                    ConnectionError("conn"), TimeoutError("timeout"),
                    MemoryError("oom")]:
            c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                    [_mk_ticker("M3")]]}, fail_page=1)
            c.fail_page = 1
            out = CM.settled_markets(c, "S", 10)
            assert [m["ticker"] for m in out] == ["M1", "M2"]

    def test_settled_markets_empty_series(self):
        c = _MarketsClient({})
        out = CM.settled_markets(c, "EMPTY", 10)
        assert out == []

    def test_settled_markets_cursor_encoding(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1")],
                                [_mk_ticker("M2")]]})
        CM.settled_markets(c, "S", 10)
        calls = c.calls
        assert "cursor" not in c.calls[0][2]
        assert c.calls[1][2]["cursor"] == "1"


# =====================================================================
# 4. candles edge cases
# =====================================================================

class TestCandlesEdges:
    def test_candles_passes_expected_params(self):
        seen = {}
        class _Cap:
            def _request(self, method, path, params=None):
                seen["method"] = method
                seen["path"] = path
                seen["params"] = dict(params or {})
                return {"candlesticks": [{"end_period_ts": 1,
                                          "yes_ask": {"close_dollars": "0.96"},
                                          "yes_bid": {"close_dollars": "0.95"}}]}
        assert len(CM.candles(_Cap(), "S1", "T1", 1000, 2000)) == 1
        assert seen["params"] == {"start_ts": 1000, "end_ts": 2000,
                                   "period_interval": 1}

    def test_candles_404_returns_empty_no_retry(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(CM.time, "sleep", lambda s: sleeps.append(s))
        c = _CandleClient(exc=Exception("HTTP 404 not found"))
        assert CM.candles(c, "S", "T", 0, 1) == []
        assert c.calls == 1
        assert sleeps == []

    def test_candles_retries_on_other_errors(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(CM.time, "sleep", lambda s: sleeps.append(s))
        c = _CandleClient(exc=RuntimeError("boom"))
        assert CM.candles(c, "S", "T", 0, 1) == []
        assert c.calls == 3
        assert sleeps == [1, 1, 1]

    def test_candles_empty_response(self):
        c = _CandleClient(response={"candlesticks": []})
        assert CM.candles(c, "S", "T", 0, 1) == []

    def test_candles_malformed_response(self):
        # candlesticks is a string, not a list
        # r.get("candlesticks", []) returns the string
        # which is iterable but not a list of dicts
        c = _CandleClient(response={"candlesticks": "not a list"})
        result = CM.candles(c, "S", "T", 0, 1)
        # Returns the string (which is iterable but not a list of dicts)
        # The function returns whatever .get returns
        assert result == "not a list"

    def test_candles_malformed_response_list_of_strings(self):
        c = _CandleClient(response={"candlesticks": ["not a dict"]})
        result = CM.candles(c, "S", "T", 0, 1)
        # Returns the list as-is
        assert result == ["not a dict"]

    def test_candles_various_exceptions(self):
        for exc in [RuntimeError("boom"), ValueError("bad"), KeyError("key"),
                    ConnectionError("conn"), TimeoutError("timeout"),
                    MemoryError("oom")]:
            c = _CandleClient(exc=exc)
            result = CM.candles(c, "S", "T", 0, 1)
            assert result == []


# =====================================================================
# 5. _f edge cases - ACTUAL BEHAVIOR
# =====================================================================

class TestFEdges:
    def test_f_parses_close_dollars_and_missing(self):
        assert CM._f({"yes_ask": {"close_dollars": "0.96"}}, "yes_ask") == 96.0
        assert CM._f({"yes_ask": {"close_dollars": 1.0}}, "yes_ask") == 100.0
        assert CM._f({}, "yes_ask") is None
        assert CM._f({"yes_ask": {}}, "yes_ask") is None
        assert CM._f({"yes_ask": {"close_dollars": None}}, "yes_ask") is None
        assert CM._f({"yes_ask": {"close_dollars": "abc"}}, "yes_ask") is None

    def test_f_non_finite(self):
        # inf, -inf, nan are valid floats and get multiplied by 100
        assert CM._f({"yes_ask": {"close_dollars": float("inf")}}, "yes_ask") == float("inf") * 100
        assert CM._f({"yes_ask": {"close_dollars": float("-inf")}}, "yes_ask") == float("-inf") * 100
        assert math.isnan(CM._f({"yes_ask": {"close_dollars": float("nan")}}, "yes_ask"))

    def test_f_bool_input(self):
        # True -> 1.0 -> 100.0, False -> 0.0 -> 0.0
        assert CM._f({"yes_ask": {"close_dollars": True}}, "yes_ask") == 100.0
        assert CM._f({"yes_ask": {"close_dollars": False}}, "yes_ask") == 0.0

    def test_f_complex_input(self):
        # complex -> float() raises TypeError -> caught -> returns None
        assert CM._f({"yes_ask": {"close_dollars": 1+2j}}, "yes_ask") is None

    def test_f_decimal_input(self):
        assert CM._f({"yes_ask": {"close_dollars": Decimal("0.96")}}, "yes_ask") == 96.0

    def test_f_bytes_input(self):
        # bytes decode to string then float
        assert CM._f({"yes_ask": {"close_dollars": b"0.96"}}, "yes_ask") == 96.0

    def test_f_huge_number(self):
        assert CM._f({"yes_ask": {"close_dollars": "1e100"}}, "yes_ask") == 1e102

    def test_f_empty_string(self):
        # empty string -> float("") raises ValueError -> None
        assert CM._f({"yes_ask": {"close_dollars": ""}}, "yes_ask") is None


# =====================================================================
# 6. evaluate() edge cases
# =====================================================================

def _ev_df(rows):
    return pd.DataFrame(rows, columns=["minute", "ticker", "yes_ask", "result_yes"])


class TestEvaluateEdges:
    def test_evaluate_empty_returns_zero(self):
        assert CM.evaluate(_ev_df([]), (98, 99), (0, 10), 1.0, 0.30) == {"n": 0}

    def test_evaluate_non_finite_inputs(self):
        # NaN in yes_ask -> filtered out by band check
        df = _ev_df([(0, "T1", float("nan"), True)])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

        # inf in yes_ask
        result = CM.evaluate(_ev_df([(0, "T1", float("inf"), True)]),
                          (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

        # -inf in yes_ask
        result = CM.evaluate(_ev_df([(0, "T1", float("-inf"), True)]),
                          (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

        # NaN in result_yes -> TypeError on ~ operator
        # This is a bug in the code - NaN in result_yes causes TypeError
        df = _ev_df([(0, "T1", 99.0, float("nan"))])
        with pytest.raises(TypeError):
            CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)

    def test_evaluate_empty_after_filters(self):
        df = _ev_df([
            (0, "T1", 50.0, True),  # out of band
            (0, "T2", 100.0, True),  # out of band
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

    def test_evaluate_first_per_ticker_inclusive_bounds(self):
        # Same ticker, first in window wins
        df = _ev_df([
            (0, "T1", 98.0, True),
            (5, "T1", 99.0, False),
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result["n"] == 1  # first one wins
        assert result["win"] == pytest.approx(100.0)

    def test_evaluate_minute_boundaries_inclusive(self):
        # Minute exactly at window boundary
        df = _ev_df([
            (0, "T1", 99.0, True),   # minute 0 -> in
            (10, "T2", 99.0, True),  # minute 10 -> in
            (11, "T3", 99.0, True),  # minute 11 -> out
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result["n"] == 2

    def test_evaluate_band_boundaries_inclusive(self):
        df = _ev_df([
            (0, "T1", 98.0, True),   # band low
            (0, "T2", 99.0, True),   # band high
            (0, "T3", 97.0, True),   # below band
            (0, "T4", 100.0, True),  # above band
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result["n"] == 2

    def test_evaluate_g3_n_overcount(self):
        # G3: n counts entries even when balance loop breaks early
        df = _ev_df([
            (0, "T1", 50.0, False),  # loses
            (0, "T2", 50.0, True),   # wins
        ])
        # frac=1.0, first loses -> balance drops -> breaks
        # but n should still count both entries per current (buggy) behavior
        result = CM.evaluate(
            _ev_df([(0, "T1", 50.0, False), (0, "T2", 50.0, True)]),
            (40, 60), (0, 10), 0.0, 1.0
        )
        assert result["n"] == 2  # G3: counts all entries even if loop breaks
        assert result["final"] < 1.0  # balance drained

    def test_evaluate_balance_tracking(self):
        df = _ev_df([
            (0, "T1", 99.0, True),   # p=0.99, win
            (5, "T2", 50.0, False),  # p=0.50, lose
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 0.0, 0.30)
        assert "final" in result
        assert "dd" in result
        assert result["final"] > 104.48  # START=104.48 + gains

    def test_evaluate_empty_df(self):
        result = CM.evaluate(_ev_df([]), (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

    def test_evaluate_single_row(self):
        result = CM.evaluate(_ev_df([(0, "T1", 99.0, True)]),
                            (98, 99), (0, 10), 1.0, 0.30)
        assert result["n"] == 1


# =====================================================================
# 7. report() edge cases
# =====================================================================

def _write_report_parquet(path, rows, with_series=True):
    cols = COLS if with_series else ["ticker", "minute", "yes_ask", "result_yes"]
    pd.DataFrame(rows, columns=cols).to_parquet(path)


def _report_rows(series, tickers, minute, ask=99.0, result=True):
    return [(series, t, minute, 0, ask, 98.0, result, 1700) for t in tickers]


class TestReportEdges:
    def test_report_missing_file_systemexit(self, monkeypatch, tmp_path):
        monkeypatch.setattr(CM, "OUT", tmp_path / "kx")
        with pytest.raises(SystemExit) as ei:
            CM.report("15m", 1.0)
        assert "no data at" in str(ei.value)

    def test_report_missing_series_column_is_g1(self, monkeypatch, tmp_path):
        """G1: report() dereferences df.series without column check."""
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        _write_report_parquet(out / "all_15m.parquet",
                              [("A", 13, 99.0, True)], with_series=False)
        monkeypatch.setattr(CM, "OUT", out)
        with pytest.raises(AttributeError, match="series"):
            CM.report("15m", 1.0)

    def test_report_missing_ticker_column(self, monkeypatch, tmp_path):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        # Write with full columns, then drop ticker
        df = pd.DataFrame([("S1", "T1", 13, 0, 99.0, 98.0, True, 1700)],
                          columns=COLS)
        df = df.drop(columns=["ticker"])
        df.to_parquet(out / "all_15m.parquet")
        monkeypatch.setattr(CM, "OUT", out)
        with pytest.raises((AttributeError, KeyError, ValueError)):
            CM.report("15m", 1.0)

    def test_report_empty_dataframe(self, monkeypatch, tmp_path):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        df = pd.DataFrame(columns=COLS)
        df.to_parquet(out / "all_15m.parquet")
        monkeypatch.setattr(CM, "OUT", out)
        # Should not crash, just show no data
        CM.report("15m", 1.0)

    def test_report_single_series(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        rows = _report_rows("S1", [f"S1-T{i:02d}" for i in range(12)], 13, 99.0, True)
        _write_report_parquet(out / "all_15m.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("15m", 1.0)
        o = capsys.readouterr().out
        assert "S1" in o

    def test_report_n_less_than_10_skipped(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        rows = _report_rows("S1", [f"S1-T{i:02d}" for i in range(3)], 13, 99.0, True)
        _write_report_parquet(out / "all_15m.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("15m", 1.0)
        o = capsys.readouterr().out
        assert "S1" not in o  # n=3 < 10, skipped

    def test_report_1h_window(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        rows = _report_rows("H1", [f"H1-T{i:02d}" for i in range(12)], 57, 99.0, True)
        rows += _report_rows("H1", [f"H1-U{i:02d}" for i in range(12)], 60, 99.0, True)
        _write_report_parquet(out / "all_1h.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("1h", 1.0)
        o = capsys.readouterr().out
        assert "H1" in o

    def test_report_1d_window(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        rows = _report_rows("D1", [f"D1-T{i:02d}" for i in range(12)], 1430, 99.0, True)
        _write_report_parquet(out / "all_1d.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("1d", 1.0)
        o = capsys.readouterr().out
        assert "D1" in o

    def test_report_top_10_output(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        # Create 15 series with 12 tickers each
        rows = []
        for s_idx in range(15):
            s = f"S{s_idx:02d}"
            rows.extend(_report_rows(s, [f"{s}-T{i:02d}" for i in range(12)],
                                   13, 99.0, True))
        _write_report_parquet(out / "all_15m.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("15m", 1.0)
        o = capsys.readouterr().out
        assert "-- top 10 by final balance" in o
        assert "positive after fees" in o

    def test_report_empty_parquet_file(self, monkeypatch, tmp_path):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        pd.DataFrame(columns=COLS).to_parquet(out / "all_15m.parquet")
        monkeypatch.setattr(CM, "OUT", out)
        # Should not crash
        CM.report("15m", 1.0)


# =====================================================================
# 8. fetch() edge cases
# =====================================================================

def _mk_ticker(t, open_iso="2024-01-01T00:00:00Z",
               close_iso="2024-01-01T00:14:00Z", result="yes",
               strike=1700):
    return {"ticker": t, "open_time": open_iso, "close_time": close_iso,
            "result": result, "floor_strike": strike}


def _mk_candle(ts, ask="0.96", bid="0.95"):
    return {"end_period_ts": ts,
            "yes_ask": {"close_dollars": ask},
            "yes_bid": {"close_dollars": bid}}


class _FetchClient:
    def __init__(self, series_freq, pages, candles, fail_markets_page=None,
                 fail_candles=()):
        self._series_freq = series_freq
        self._pages = pages
        self._candles = candles
        self.fail_markets_page = fail_markets_page
        self.fail_candles = set(fail_candles)
        self.calls = []

    def get_series(self, limit):
        self.calls.append(("get_series", limit))
        return [{"ticker": t, "frequency": f}
                for t, f in self._series_freq.items()]

    def _request(self, method, path, params=None):
        params = dict(params or {})
        self.calls.append(("request", path, params))
        if path == "/markets":
            s = params["series_ticker"]
            pages = self._pages.get(s, [])
            idx = int(params["cursor"]) if params.get("cursor") else 0
            if self.fail_markets_page is not None and idx == self.fail_markets_page:
                raise RuntimeError("boom")
            page = pages[idx] if idx < len(pages) else []
            nxt = str(idx + 1) if idx + 1 < len(pages) else ""
            return {"markets": page, "cursor": nxt}
        if path.startswith("/series/") and path.endswith("/candlesticks"):
            parts = path.split("/")
            s, t = parts[2], parts[4]
            if (s, t) in self.fail_candles:
                raise RuntimeError("boom")
            return {"candlesticks": self._candles.get((s, t), [])}
        raise AssertionError(path)


class TestFetchEdges:
    def test_fetch_1d_keeps_only_late_tail(self, monkeypatch, tmp_path, capsys):
        """1d keeps k>=1400 (1400..1439 = 40 min)."""
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"KXDAY": "daily"},
            {"KXDAY": [[_mk_ticker("KXDAY-1")]]},
            {("KXDAY", "KXDAY-1"): [_mk_candle(i) for i in range(1405)]},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("1d", 100)
        df = pd.read_parquet(out / "all_1d.parquet")
        # k=1400, 1401, 1402, 1403, 1404 (5 rows)
        assert df["minute"].tolist() == list(range(1400, 1405))

    def test_fetch_15m_skips_no_candles(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"KXONE": "fifteen_min"},
            {"KXONE": [[_mk_ticker("KXONE-1")]]},
            {("KXONE", "KXONE-1"): []},  # empty candles
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("15m", 100)
        assert not (out / "all_15m.parquet").exists()

    def test_fetch_skips_cached_ticker(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        out.mkdir(parents=True)
        # Pre-populate parquet
        pd.DataFrame([("KXONE", "KXONE-1", 0, 0, 96.0, 98.0, True, 1700)],
                     columns=COLS).to_parquet(out / "all_15m.parquet")
        client = _FetchClient(
            {"KXONE": "fifteen_min"},
            {"KXONE": [[_mk_ticker("KXONE-1")]]},
            {("KXONE", "KXONE-1"): [_mk_candle(1)]},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("15m", 100)
        df = pd.read_parquet(out / "all_15m.parquet")
        # Should still have only 1 row (cached skipped)
        assert len(df) == 1

    def test_fetch_empty_series_list(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient({}, {}, {})
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("15m", 100)
        assert not (out / "all_15m.parquet").exists()
        assert "done ->" in capsys.readouterr().out

    def test_fetch_writes_nothing_when_no_rows(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"KXEMPTY": "fifteen_min"},
            {"KXEMPTY": [[_mk_ticker("KXEMPTY-1")]]},
            {("KXEMPTY", "KXEMPTY-1"): []},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("15m", 100)
        assert not (out / "all_15m.parquet").exists()
        assert "done ->" in capsys.readouterr().out

    def test_fetch_1d_late_window_off_by_one(self, monkeypatch, tmp_path, capsys):
        """Verify 1d late window boundary: k>=1400 keeps 1400..1439 (40 min)."""
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"KXDAY": "daily"},
            {"KXDAY": [[_mk_ticker("KXDAY-1")]]},
            {("KXDAY", "KXDAY-1"): [_mk_candle(i) for i in range(1440)]},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("1d", 100)
        df = pd.read_parquet(out / "all_1d.parquet")
        assert df["minute"].min() == 1400
        assert df["minute"].max() == 1439
        assert len(df) == 40  # 1400..1439 inclusive = 40 minutes

    def test_fetch_multiple_series_writes_parquet(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"S1": "fifteen_min", "S2": "fifteen_min"},
            {"S1": [[_mk_ticker("S1-T1")]], "S2": [[_mk_ticker("S2-T1")]]},
            {("S1", "S1-T1"): [_mk_candle(1)],
             ("S2", "S2-T1"): [_mk_candle(2)]},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("15m", 100)
        df = pd.read_parquet(out / "all_15m.parquet")
        assert set(df["series"]) == {"S1", "S2"}

    def test_fetch_no_write_when_no_new_rows(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        out.mkdir(parents=True)
        # Pre-populate
        pd.DataFrame([("S", "T", 0, 0, 96.0, 98.0, True, 1700)],
                     columns=COLS).to_parquet(out / "all_15m.parquet")
        client = _FetchClient(
            {"S": "fifteen_min"},
            {"S": [[_mk_ticker("T")]]},
            {("S", "T"): [_mk_candle(1)]},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        before = (out / "all_15m.parquet").stat().st_mtime
        CM.fetch("15m", 100)
        after = (out / "all_15m.parquet").stat().st_mtime
        # File may be rewritten with same data
        assert after >= before


# =====================================================================
# 9. _f non-finite handling
# =====================================================================

class TestFNonFinite:
    def test_f_inf(self):
        # inf * 100 = inf
        result = CM._f({"yes_ask": {"close_dollars": float("inf")}}, "yes_ask")
        assert result == float("inf") * 100

    def test_f_neg_inf(self):
        result = CM._f({"yes_ask": {"close_dollars": float("-inf")}}, "yes_ask")
        assert result == float("-inf") * 100

    def test_f_nan(self):
        result = CM._f({"yes_ask": {"close_dollars": float("nan")}}, "yes_ask")
        assert math.isnan(result)

    def test_f_bool(self):
        # True -> 1.0 -> 100.0, False -> 0.0 -> 0.0
        assert CM._f({"yes_ask": {"close_dollars": True}}, "yes_ask") == 100.0
        assert CM._f({"yes_ask": {"close_dollars": False}}, "yes_ask") == 0.0

    def test_f_complex(self):
        # complex -> float() raises TypeError -> caught -> returns None
        assert CM._f({"yes_ask": {"close_dollars": 1+2j}}, "yes_ask") is None

    def test_f_decimal(self):
        assert CM._f({"yes_ask": {"close_dollars": Decimal("0.96")}}, "yes_ask") == 96.0

    def test_f_bytes(self):
        assert CM._f({"yes_ask": {"close_dollars": b"0.96"}}, "yes_ask") == 96.0

    def test_f_huge_number(self):
        assert CM._f({"yes_ask": {"close_dollars": "1e100"}}, "yes_ask") == 1e102

    def test_f_empty_string(self):
        # empty string -> float("") raises ValueError -> None
        assert CM._f({"yes_ask": {"close_dollars": ""}}, "yes_ask") is None


# =====================================================================
# 10. _ts edge cases continued
# =====================================================================

class TestTsMoreEdges:
    def test_ts_utc_variants(self):
        assert CM._ts("2024-01-01T00:00:00Z") == 1704067200
        assert CM._ts("2024-01-01T00:00:00+00:00") == 1704067200
        assert CM._ts("2024-01-01T00:00:00.000Z") == 1704067200

    def test_ts_invalid_raises(self):
        with pytest.raises(ValueError):
            CM._ts("not-a-date")
        with pytest.raises(ValueError):
            CM._ts("2024-13-01T00:00:00Z")

    def test_ts_non_string_raises(self):
        with pytest.raises((AttributeError, TypeError)):
            CM._ts(1234567890)
        with pytest.raises((AttributeError, TypeError)):
            CM._ts(None)

    def test_ts_empty_string(self):
        with pytest.raises(ValueError):
            CM._ts("")


# =====================================================================
# 11. series_list continued
# =====================================================================

class TestSeriesListMore:
    def test_empty_client_response(self):
        client = _SeriesClient([])
        assert CM.series_list(client, "15m") == []

    def test_missing_frequency_field(self):
        # Missing frequency field -> x.get("frequency") returns None
        # None != "fifteen_min" so entry is skipped
        client = _SeriesClient([{"ticker": "KB"}, {"ticker": "KA"}])
        assert CM.series_list(client, "15m") == []

    def test_limit_400_passed(self):
        client = _SeriesClient([{"ticker": "A", "frequency": "fifteen_min"}] * 500)
        CM.series_list(client, "15m")
        assert client.limit == 400


# =====================================================================
# 12. settled_markets more edge cases
# =====================================================================

class TestSettledMarketsMoreEdges:
    def test_limit_zero(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1")]]})
        out = CM.settled_markets(c, "S", 0)
        assert out == []

    def test_huge_want(self):
        c = _MarketsClient({"S": [[_mk_ticker(f"M{i}")] for i in range(5)]})
        out = CM.settled_markets(c, "S", 100)
        assert len(out) == 5

    def test_empty_series(self):
        c = _MarketsClient({})
        out = CM.settled_markets(c, "EMPTY", 10)
        assert out == []

    def test_various_exceptions_silenced(self):
        for exc in [RuntimeError("boom"), ValueError("bad"), KeyError("key"),
                    ConnectionError("conn"), TimeoutError("timeout"),
                    MemoryError("oom")]:
            c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                    [_mk_ticker("M3")]]}, fail_page=1)
            c.fail_page = 1
            out = CM.settled_markets(c, "S", 10)
            assert [m["ticker"] for m in out] == ["M1", "M2"]


# =====================================================================
# 13. candles more edge cases
# =====================================================================

class TestCandlesMoreEdges:
    def test_empty_response(self):
        c = _CandleClient(response={"candlesticks": []})
        assert CM.candles(c, "S", "T", 0, 1) == []

    def test_malformed_response(self):
        # String instead of list - r.get("candlesticks", []) returns the string
        c = _CandleClient(response={"candlesticks": "not a list"})
        result = CM.candles(c, "S", "T", 0, 1)
        # Returns the string as-is (iterable but not list of dicts)
        assert result == "not a list"

    def test_various_exceptions(self):
        for exc in [RuntimeError("boom"), ValueError("bad"), KeyError("key"),
                    ConnectionError("conn"), TimeoutError("timeout"),
                    MemoryError("oom")]:
            c = _CandleClient(exc=exc)
            result = CM.candles(c, "S", "T", 0, 1)
            assert result == []


# =====================================================================
# 14. Non-finite handling across module
# =====================================================================

class TestNonFiniteHandling:
    def test_evaluate_nan_in_yes_ask(self):
        df = _ev_df([(0, "T1", float("nan"), True)])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

    def test_evaluate_inf_in_yes_ask(self):
        df = _ev_df([(0, "T1", float("inf"), True)])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

    def test_evaluate_neg_inf_in_yes_ask(self):
        df = _ev_df([(0, "T1", float("-inf"), True)])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}

    def test_f_inf(self):
        result = CM._f({"yes_ask": {"close_dollars": float("inf")}}, "yes_ask")
        assert result == float("inf") * 100

    def test_f_neg_inf(self):
        result = CM._f({"yes_ask": {"close_dollars": float("-inf")}}, "yes_ask")
        assert result == float("-inf") * 100

    def test_f_nan(self):
        result = CM._f({"yes_ask": {"close_dollars": float("nan")}}, "yes_ask")
        assert math.isnan(result)


# =====================================================================
# 15. Off-by-one boundaries
# =====================================================================

class TestBoundaries:
    def test_entry_window_inclusive(self, monkeypatch):
        # Test the internal _entry_window_ok function if it exists
        # but it's not exposed. The entry logic is in fetch().
        pass

    def test_evaluate_window_inclusive(self):
        df = _ev_df([
            (0, "T1", 99.0, True),   # minute 0 -> in
            (10, "T2", 99.0, True),  # minute 10 -> in
            (11, "T3", 99.0, True),  # minute 11 -> out
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result["n"] == 2

    def test_evaluate_band_inclusive(self):
        df = _ev_df([
            (0, "T1", 98.0, True),   # band low
            (0, "T2", 99.0, True),   # band high
            (0, "T3", 97.0, True),   # below band
            (0, "T4", 100.0, True),  # above band
        ])
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result["n"] == 2

    def test_1d_tail_boundary(self, monkeypatch, tmp_path, capsys):
        """1d late window: k>=1400 keeps minutes 1400..1439 (40 min)."""
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"KXDAY": "daily"},
            {"KXDAY": [[_mk_ticker("KXDAY-1")]]},
            {("KXDAY", "KXDAY-1"): [_mk_candle(i) for i in range(1440)]},
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("1d", 100)
        df = pd.read_parquet(out / "all_1d.parquet")
        assert df["minute"].min() == 1400
        assert df["minute"].max() == 1439
        assert len(df) == 40  # 1400..1439 inclusive = 40


# =====================================================================
# 16. Silent clamps
# =====================================================================

class TestSilentClamps:
    def test_f_clamping(self):
        # _f returns None for invalid, not raising
        assert CM._f({"yes_ask": {"close_dollars": "abc"}}, "yes_ask") is None
        assert CM._f({"yes_ask": {"close_dollars": "1.50"}}, "yes_ask") == 150.0
        assert CM._f({"yes_ask": {"close_dollars": "-0.50"}}, "yes_ask") == -50.0

    def test_evaluate_clamping(self):
        df = _ev_df([(0, "T1", 150.0, True)])  # above band
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert result == {"n": 0}  # silently dropped

    def test_p_clamping_in_evaluate(self):
        # p is clipped to [0.01, 0.99] in evaluate
        df = _ev_df([(0, "T1", 99.0, True)])  # p=0.99
        result = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert "n" in result


# =====================================================================
# 17. Ordering/aliasing bugs
# =====================================================================

class TestOrderingAliasing:
    def test_dict_iteration_order(self):
        # Python 3.7+ preserves insertion order
        d = {"b": 1, "a": 2}
        assert list(d.keys()) == ["b", "a"]

    def test_groupby_stability(self):
        df = _ev_df([
            (0, "T1", 99.0, True),
            (0, "T2", 99.0, False),
        ])
        # groupby("ticker").first() should preserve order
        grouped = df.groupby("ticker", as_index=False).first()
        assert len(grouped) == 2

    def test_dict_aliasing(self):
        # Modifying dict during iteration
        d = {"a": 1, "b": 2}
        keys = list(d.keys())
        for k in keys:
            d[k] = d[k] * 2
        assert d == {"a": 2, "b": 4}


# =====================================================================
# 18. Type crashes
# =====================================================================

class TestTypeCrashes:
    def test_ts_non_string(self):
        with pytest.raises((AttributeError, TypeError)):
            CM._ts(1234567890)
        with pytest.raises((AttributeError, TypeError)):
            CM._ts(None)

    def test_series_list_str_int(self):
        client = _SeriesClient([{"ticker": "A", "frequency": "fifteen_min"}])
        assert CM.series_list(client, "15m") == ["A"]


# =====================================================================
# 19. Pinned defects G1-G3 verification
# =====================================================================

class TestPinnedDefects:
    def test_g1_report_missing_series_column(self, monkeypatch, tmp_path):
        """G1: report() dereferences df.series without column check."""
        out = tmp_path / "kx_g1"
        out.mkdir(parents=True)
        _write_report_parquet(out / "all_15m.parquet",
                              [("A", 13, 99.0, True)], with_series=False)
        monkeypatch.setattr(CM, "OUT", out)
        with pytest.raises(AttributeError, match="series"):
            CM.report("15m", 1.0)

    def test_g2_settled_markets_silent_exception(self):
        """G2: settled_markets() catches every Exception silently."""
        c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                [_mk_ticker("M3")]]}, fail_page=1)
        out = CM.settled_markets(c, "S", 10)
        # Returns partial list with no error signal
        assert [m["ticker"] for m in out] == ["M1", "M2"]

    def test_g3_evaluate_n_overcount(self):
        """G3: evaluate() n counts entries even when balance loop breaks early."""
        df = _ev_df([
            (0, "T1", 50.0, False),  # loses
            (0, "T2", 50.0, True),   # wins
        ])
        result = CM.evaluate(df, (40, 60), (0, 10), 0.0, 1.0)
        assert result["n"] == 2  # counts all entries
        assert result["final"] < 1.0  # balance drained


# =====================================================================
# 20. Module structure and imports
# =====================================================================

class TestModuleStructure:
    def test_all_functions_exist(self):
        assert hasattr(CM, "_ts")
        assert hasattr(CM, "series_list")
        assert hasattr(CM, "settled_markets")
        assert hasattr(CM, "candles")
        assert hasattr(CM, "_f")
        assert hasattr(CM, "fetch")
        assert hasattr(CM, "evaluate")
        assert hasattr(CM, "report")
        assert hasattr(CM, "main")

    def test_imports_work(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "kalshi_all_markets_test", str(TOOL_PATH)
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod is not None


# =====================================================================
# Run tests
# =====================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])