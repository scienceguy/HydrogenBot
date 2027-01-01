#!/usr/bin/env python3
"""GAP60-17: unit tests for scripts/kalshi_all_markets.py.

Covers:
  * _ts(): ISO-8601 (Z and numeric offset) -> epoch seconds; invalid raises.
  * series_list(): frequency mapping (15m/1h/1d), TEST exclusion, sorted
    output, get_series(limit=400).
  * settled_markets(): pagination via cursor, limit/status params, truncation
    to want, stop on empty page, silent stop on exception.
  * candles(): params (start_ts/end_ts/period_interval=1), 404 -> [] without
    retry, other errors -> 3 attempts then [].
  * _f(): close_dollars -> cents; missing/None/non-numeric -> None.
  * evaluate(): empty config -> {"n": 0}, first-per-ticker, inclusive band/window,
    fee/net/win/final/dd math, early break when the balance drains.
  * report(): missing file -> SystemExit, per-freq windows, n>=10 filtering,
    top-10 line, positive count.
  * fetch(): parquet schema/rows, 1d late tail (k>=1400), skips markets with
    no candles or unparsable times, cached-ticker skip on re-run, no write
    when no rows.
  * main(): dispatch of --fetch/--report with --per-series/--slip, exit 2 on
    no args / invalid choice.

DRY-only: every client is a fake; parquet is written under tmp_path; OUT is
monkeypatched. No live network/keys/services and no writes outside tmp_path.

REPORTED GAPS (not fixed; production edits are out of scope, pinned not
worked around):
  G1: report() dereferences df.series/df.ticker without a column check, so a
      parquet missing them raises an uncaught AttributeError.
  G2: settled_markets() catches every Exception and breaks, so a transient API
      error mid-pagination silently returns a partial list with no signal.
  G3: evaluate() sets n = len(entries) even when the balance loop breaks early
      at bal <= 1, so n overstates the trades actually applied to the balance.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/kalshi_all_markets.py")
OPEN_ISO = "2024-01-01T00:00:00Z"
CLOSE_ISO = "2024-01-01T00:14:00Z"
COLS = ["series", "ticker", "minute", "end_ts", "yes_ask", "yes_bid",
        "result_yes", "strike"]


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "kalshi_all_markets_gap60_17", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()
pd = CM.pd


# ---------------------------------------------------------------------------
# helpers / fakes
# ---------------------------------------------------------------------------

def _mk_ticker(t, open_iso=OPEN_ISO, close_iso=CLOSE_ISO, result="yes",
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
    """pages[series] is a list of pages; each page is a list of market dicts."""

    def __init__(self, pages_by_series, fail_page=None):
        self._pages = pages_by_series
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


# ---------------------------------------------------------------------------
# _ts
# ---------------------------------------------------------------------------

class TestTs:
    def test_ts_parses_z_and_numeric_offset(self):
        assert CM._ts("2024-01-01T00:00:00Z") == 1704067200
        assert CM._ts("2024-01-01T01:00:00+01:00") == 1704067200
        assert CM._ts("2024-06-01T12:00:00.500Z") == 1717243200

    def test_ts_invalid_raises(self):
        with pytest.raises(ValueError):
            CM._ts("not-a-date")


# ---------------------------------------------------------------------------
# series_list
# ---------------------------------------------------------------------------

class TestSeriesList:
    def test_series_list_filters_frequency_test_and_sorts(self):
        client = _SeriesClient([
            {"ticker": "KB", "frequency": "fifteen_min"},
            {"ticker": "KA", "frequency": "fifteen_min"},
            {"ticker": "KTEST", "frequency": "fifteen_min"},
            {"ticker": "KH", "frequency": "hourly"},
            {"ticker": "KD", "frequency": "daily"},
        ])
        assert CM.series_list(client, "15m") == ["KA", "KB"]
        assert CM.series_list(client, "1h") == ["KH"]
        assert CM.series_list(client, "1d") == ["KD"]
        assert client.limit == 400


# ---------------------------------------------------------------------------
# settled_markets
# ---------------------------------------------------------------------------

class TestSettledMarkets:
    def test_settled_markets_paginates_and_truncates(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                [_mk_ticker("M3"), _mk_ticker("M4")]]})
        out = CM.settled_markets(c, "S", 3)
        assert [m["ticker"] for m in out] == ["M1", "M2", "M3"]
        assert len(c.calls) == 2
        first = c.calls[0][2]
        assert first["status"] == "settled"
        assert first["limit"] == 1000
        assert first["series_ticker"] == "S"
        assert "cursor" not in first
        assert c.calls[1][2]["cursor"] == "1"

    def test_settled_markets_stops_on_empty_page(self):
        c = _MarketsClient({"S": [[_mk_ticker("M1")], []]})
        assert [m["ticker"] for m in CM.settled_markets(c, "S", 10)] == ["M1"]

    def test_settled_markets_silent_truncation_on_exception_is_gap(self):
        # GAP (reported, not fixed): any Exception (including a transient API
        # error) breaks the pagination silently, so the caller gets a partial
        # list with no signal. Pinned, not worked around.
        c = _MarketsClient({"S": [[_mk_ticker("M1"), _mk_ticker("M2")],
                                [_mk_ticker("M3")]]}, fail_page=1)
        assert [m["ticker"] for m in CM.settled_markets(c, "S", 10)] == ["M1", "M2"]


# ---------------------------------------------------------------------------
# candles
# ---------------------------------------------------------------------------

class TestCandles:
    def test_candles_passes_expected_params(self):
        seen = {}

        class _Cap:
            def _request(self, method, path, params=None):
                seen["method"] = method
                seen["path"] = path
                seen["params"] = dict(params or {})
                return {"candlesticks": [_mk_candle(1)]}

        assert len(CM.candles(_Cap(), "S1", "T1", 1000, 2000)) == 1
        assert seen["method"] == "GET"
        assert seen["path"] == "/series/S1/markets/T1/candlesticks"
        assert seen["params"] == {"start_ts": 1000, "end_ts": 2000,
                                 "period_interval": 1}

    def test_candles_404_returns_empty_without_retry(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(CM.time, "sleep", lambda s: sleeps.append(s))
        c = _CandleClient(exc=Exception("HTTP 404 not found"))
        assert CM.candles(c, "S", "T", 0, 1) == []
        assert c.calls == 1
        assert sleeps == []

    def test_candles_retries_then_returns_empty_on_other_error(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(CM.time, "sleep", lambda s: sleeps.append(s))
        c = _CandleClient(exc=RuntimeError("boom"))
        assert CM.candles(c, "S", "T", 0, 1) == []
        assert c.calls == 3
        assert sleeps == [1, 1, 1]


# ---------------------------------------------------------------------------
# _f
# ---------------------------------------------------------------------------

class TestF:
    def test_f_parses_close_dollars_and_missing(self):
        assert CM._f({"yes_ask": {"close_dollars": "0.96"}}, "yes_ask") == 96.0
        assert CM._f({"yes_ask": {"close_dollars": 1.0}}, "yes_ask") == 100.0
        assert CM._f({}, "yes_ask") is None
        assert CM._f({"yes_ask": {}}, "yes_ask") is None
        assert CM._f({"yes_ask": {"close_dollars": None}}, "yes_ask") is None
        assert CM._f({"yes_ask": {"close_dollars": "abc"}}, "yes_ask") is None


# ---------------------------------------------------------------------------
# evaluate()
# ---------------------------------------------------------------------------

class TestEvaluate:
    def test_evaluate_empty_returns_zero(self):
        df = _ev_df([(0, "T1", 50.0, True)])
        assert CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30) == {"n": 0}
        assert CM.evaluate(_ev_df([]), (98, 99), (0, 10), 1.0, 0.30) == {"n": 0}

    def test_evaluate_first_per_ticker_inclusive_bounds_and_math(self):
        # T1 ask 98 win; T2 ask 99 lose; slip 1 -> both p clipped to 0.99
        df = _ev_df([(0, "T1", 98.0, True), (0, "T2", 99.0, False)])
        m = CM.evaluate(df, (98, 99), (0, 10), 1.0, 0.30)
        assert m["n"] == 2
        assert m["win"] == pytest.approx(50.0)
        # p = 0.99 each; fee = 0.07*0.99*0.01 = 0.000693
        # net1 = 0.01 - 0.000693; net2 = -0.99 - 0.000693
        assert m["net_c"] == pytest.approx(-49.0693, abs=0.01)
        assert m["fees"] == pytest.approx(0.001386, abs=1e-9)
        assert m["final"] == pytest.approx(73.3203, abs=0.01)
        assert m["dd"] == pytest.approx(30.022, abs=0.05)

    def test_evaluate_filters_out_of_band_and_out_of_window(self):
        # A: minute 0 ask 97 is out of band, minute 5 ask 99 is in band and
        #    must be the entry. B: minute 20 is outside the window. C: ask
        #    100 is above the band. D: ask 98 in band at minute 0.
        df = _ev_df([
            (0, "A", 97.0, False),
            (5, "A", 99.0, True),
            (20, "B", 99.0, True),
            (0, "C", 100.0, True),
            (0, "D", 98.0, True),
        ])
        m = CM.evaluate(df, (98, 99), (0, 10), 0.0, 0.30)
        assert m["n"] == 2  # A (minute 5) and D only
        assert m["win"] == pytest.approx(100.0)
        # p 0.99 and 0.98, slip 0: fees 0.000693 and 0.001372
        assert m["net_c"] == pytest.approx(1.39675, abs=0.001)
        assert m["dd"] == pytest.approx(0.0)

    def test_evaluate_ruin_breaks_early_n_counts_entries(self):
        # frac 1.0 with a draining loss first: the loop breaks at bal <= 1,
        # but n still reports len(entries) (G3 metric quirk, pinned).
        df = _ev_df([(0, "T1", 50.0, False), (0, "T2", 50.0, True)])
        m = CM.evaluate(df, (40, 60), (0, 10), 0.0, 1.0)
        assert m["n"] == 2
        assert m["final"] < 1.0
        assert m["dd"] == pytest.approx(103.5, abs=0.5)


# ---------------------------------------------------------------------------
# report()
# ---------------------------------------------------------------------------

class TestReport:
    def test_report_missing_file_systemexit(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(CM, "OUT", tmp_path / "kx")
        with pytest.raises(SystemExit) as ei:
            CM.report("15m", 1.0)
        assert "no data at" in str(ei.value)

    def test_report_tables_and_skips_small_series(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        rows = _report_rows("S1", [f"S1-T{i:02d}" for i in range(12)], 13, 99.0, True)
        rows += _report_rows("S2", [f"S2-T{i:02d}" for i in range(3)], 13, 99.0, True)
        _write_report_parquet(out / "all_15m.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("15m", 1.0)
        o = capsys.readouterr().out
        assert re.search(r"S1\s+98-99 m13-14\s+12\b", o)
        assert "S2" not in o  # n=3 < 10, skipped
        assert ("4 series-config pairs with n>=10; 4 positive after fees"
                in o)
        assert "-- top 10 by final balance" in o

    def test_report_uses_per_freq_window_1h(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        rows = _report_rows("H1", [f"H1-T{i:02d}" for i in range(12)], 57, 99.0, True)
        rows += _report_rows("H1", [f"H1-U{i:02d}" for i in range(12)], 60, 99.0, True)
        _write_report_parquet(out / "all_1h.parquet", rows)
        monkeypatch.setattr(CM, "OUT", out)
        CM.report("1h", 1.0)
        o = capsys.readouterr().out
        # 1h window is (55,59): the minute-60 tickers must not be counted
        assert re.search(r"H1\s+98-99 m55-59\s+12\b", o)

    def test_report_missing_series_column_is_gap(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        out.mkdir(parents=True)
        _write_report_parquet(out / "all_15m.parquet",
                             [("A", 13, 99.0, True)], with_series=False)
        monkeypatch.setattr(CM, "OUT", out)
        # GAP (reported, not fixed): report() reads df.series with no column
        # check -> uncaught AttributeError. Pinned.
        with pytest.raises(AttributeError, match="series"):
            CM.report("15m", 1.0)


# ---------------------------------------------------------------------------
# fetch()
# ---------------------------------------------------------------------------

class TestFetch:
    def test_fetch_writes_parquet_and_skips_cached(self, monkeypatch, tmp_path, capsys):
        out = tmp_path / "kx"
        monkeypatch.setattr(CM, "OUT", out)
        client = _FetchClient(
            {"KXONE": "fifteen_min", "KXTEST": "fifteen_min",
             "KXTWO": "fifteen_min"},
            {"KXONE": [[_mk_ticker("KXONE-1")]],
             "KXTEST": [[_mk_ticker("KXTEST-1")]],
             "KXTWO": [[_mk_ticker("KXTWO-1", result="no"),
                        _mk_ticker("KXTWO-2")]]},
            {("KXONE", "KXONE-1"): [_mk_candle(1), _mk_candle(2)],
             ("KXTWO", "KXTWO-1"): [_mk_candle(3)],
             ("KXTWO", "KXTWO-2"): []},  # no candles -> skipped
        )
        monkeypatch.setattr(CM, "KalshiClient", lambda: client)
        CM.fetch("15m", 100)
        df = pd.read_parquet(out / "all_15m.parquet")
        assert list(df.columns) == COLS
        assert set(df["series"]) == {"KXONE", "KXTWO"}  # KXTEST filtered
        assert set(df["ticker"]) == {"KXONE-1", "KXTWO-1"}  # no-candle skipped
        assert df[df.ticker == "KXONE-1"]["minute"].tolist() == [0, 1]
        assert df[df.ticker == "KXTWO-1"]["yes_ask"].tolist() == [96.0]
        assert bool(df[df.ticker == "KXTWO-1"]["result_yes"].iloc[0]) is False
        assert "2 15m series" in capsys.readouterr().out

        before = (out / "all_15m.parquet").read_bytes()
        CM.fetch("15m", 100)
        o2 = capsys.readouterr().out
        assert "2 markets already cached" in o2
        assert (out / "all_15m.parquet").read_bytes() == before

    def test_fetch_1d_keeps_only_late_tail(self, monkeypatch, tmp_path, capsys):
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
        assert df["minute"].tolist() == list(range(1400, 1405))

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


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_no_args_exits_2(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["prog"])
        with pytest.raises(SystemExit) as ei:
            CM.main()
        assert ei.value.code == 2

    def test_main_invalid_choice_exits_2(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["prog", "--fetch", "5m"])
        with pytest.raises(SystemExit) as ei:
            CM.main()
        assert ei.value.code == 2

    def test_main_fetch_and_report_dispatch(self, monkeypatch):
        calls = []
        monkeypatch.setattr(CM, "fetch",
                            lambda *a, **k: calls.append(("fetch", a, k)))
        monkeypatch.setattr(CM, "report",
                            lambda *a, **k: calls.append(("report", a, k)))
        monkeypatch.setattr(sys, "argv",
                            ["prog", "--fetch", "15m", "--per-series", "7",
                             "--report", "1h", "--slip", "2.5"])
        assert CM.main() == 0
        assert calls == [("fetch", ("15m", 7), {}), ("report", ("1h", 2.5), {})]

    def test_main_report_only_forwards_defaults(self, monkeypatch):
        calls = []
        monkeypatch.setattr(CM, "report",
                            lambda *a, **k: calls.append(("report", a, k)))
        monkeypatch.setattr(sys, "argv", ["prog", "--report", "1d"])
        assert CM.main() == 0
        assert calls == [("report", ("1d", 1.0), {})]