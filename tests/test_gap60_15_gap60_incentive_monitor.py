"""GAP60-15: contract tests for scripts/incentive_monitor.py.

DRY-only: the Kalshi GET is monkeypatched (v.fetch / v.programs fetcher
argument / urllib.request.urlopen); no network, no keys, no orders. Every
fixture is an in-memory program list.

Contract under test:
  * match(text): case-insensitive watchlist series substring; returns the
    first WATCH_SERIES entry that appears (WATCH_SERIES order, not text
    order); None for empty/None/foreign text.
  * programs(fetcher, pages): paginated with status/type/limit=10000 and a
    cursor on every page after the first; stops when next_cursor is falsy;
    treats a None page as {}; stops after the page cap and returns what it
    has; does not dedupe across pages.
  * observe(fetcher, now): builds the documented doc (ts int, total_programs,
    watchlist list, matched == len(programs), matched_tickers == market
    tickers, alert bool, reason only when matched, programs entries with the
    exact five keys), matches series_ticker then market_ticker then
    event_ticker, and counts non-watchlist programs in total but not matched.
  * run(fetcher, now, out_path): appends one sorted-key JSON line per call,
    creates parent dirs, writes nothing when out_path is None, returns the
    observe doc.
  * fetch(params): urlencodes params, sends the monitor UA and timeout=60,
    parses JSON, wraps HTTPError in RuntimeError("HTTP <code>: ...") and lets
    other errors propagate loud.
  * main(argv): prints one JSON object with job="incentive-monitor" and
    returns 0 on success; on any exception prints alert/error JSON starting
    "UNREADABLE" and returns 1; passes "-" through as out_path=None and the
    default as DEFAULT_OUT.
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "incentive_monitor.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import incentive_monitor as m  # noqa: E402


def _program(series=None, market=None, event=None, reward=None, size=None):
    p = {}
    if series is not None:
        p["series_ticker"] = series
    if market is not None:
        p["market_ticker"] = market
    if event is not None:
        p["event_ticker"] = event
    if reward is not None:
        p["period_reward"] = reward
    if size is not None:
        p["target_size_fp"] = size
    return p


def _pages(*pages):
    """A fetcher that returns each page in turn and repeats the last."""
    it = iter(pages)

    def fetcher(params):
        try:
            return next(it)
        except StopIteration:
            return pages[-1]

    return fetcher


# --- match ------------------------------------------------------------------


def test_match_returns_series_case_insensitive():
    assert m.match("kxbtc15m") == "KXBTC15M"
    assert m.match("KxEth15M") == "KXETH15M"


def test_match_returns_first_watchlist_entry_not_first_in_text():
    # WATCH_SERIES order wins, not the order the tokens appear in the text
    assert m.match("KXETH15M KXBTC15M") == "KXBTC15M"
    assert m.match("KXDOGE15M KXBTC15M KXSOL15M") == "KXBTC15M"


def test_match_none_for_empty_none_and_foreign():
    assert m.match("") is None
    assert m.match(None) is None
    assert m.match("KXEIACRUDEW") is None
    assert m.match("KXMSCATFISH") is None


def test_match_is_substring_so_embedded_token_matches():
    # documented behaviour: a plain substring test, not a word-boundary match
    assert m.match("prefix-KXBTC15M-suffix") == "KXBTC15M"
    # OBSERVATION (not red): a LOG-HORIZON ticker that embeds a watchlist token
    # would false-positive; the real LOG-HORIZON naming is not in this tree, so
    # the owner should confirm it does not contain "KXBTC15M"-style tokens.
    assert m.match("KXBTC15M-LOG-HORIZON") == "KXBTC15M"


# --- programs ----------------------------------------------------------------


def test_programs_single_page_no_cursor(monkeypatch):
    seen = []

    def fetcher(params):
        seen.append(params)
        return {"incentive_programs": [_program(series="KXBTC15M")],
                "next_cursor": ""}

    rows = m.programs(fetcher)
    assert len(rows) == 1
    assert seen == [{"status": "active", "type": "liquidity", "limit": 10000}]


def test_programs_follows_cursor_and_sets_params(monkeypatch):
    seen = []

    def fetcher(params):
        seen.append(params)
        if "cursor" not in params:
            return {"incentive_programs": [_program(series="KXBTC15M")],
                    "next_cursor": "CUR1"}
        return {"incentive_programs": [_program(series="KXETH15M")],
                "next_cursor": ""}

    rows = m.programs(fetcher)
    assert [r["series_ticker"] for r in rows] == ["KXBTC15M", "KXETH15M"]
    assert seen[0] == {"status": "active", "type": "liquidity", "limit": 10000}
    assert seen[1]["cursor"] == "CUR1"
    assert seen[1]["limit"] == 10000


def test_programs_none_page_is_empty_and_stops(monkeypatch):
    rows = m.programs(lambda params: None)
    assert rows == []


def test_programs_missing_key_is_empty(monkeypatch):
    assert m.programs(lambda params: {"next_cursor": ""}) == []


def test_programs_page_cap_stops_and_returns_collected(monkeypatch):
    calls = []

    def fetcher(params):
        calls.append(params)
        return {"incentive_programs": [_program(series="KXBTC15M")],
                "next_cursor": "ALWAYS"}

    rows = m.programs(fetcher, pages=3)
    assert len(rows) == 3
    assert len(calls) == 3
    assert calls[-1]["cursor"] == "ALWAYS"


def test_programs_does_not_dedupe_across_pages(monkeypatch):
    dup = _program(series="KXBTC15M")

    def fetcher(params):
        return {"incentive_programs": [dup], "next_cursor": "C" if "cursor" not in params else ""}

    rows = m.programs(fetcher)
    assert len(rows) == 2


# --- observe -----------------------------------------------------------------


def test_observe_document_shape_and_no_hits(monkeypatch):
    doc = m.observe(fetcher=lambda params: {"incentive_programs": [
        _program(series="KXEIACRUDEW"), _program(series="KXMSCATFISH")]},
        now=1_700_000_000)
    assert doc["ts"] == 1_700_000_000
    assert isinstance(doc["ts"], int)
    assert doc["total_programs"] == 2
    assert doc["watchlist"] == list(m.WATCH_SERIES)
    assert doc["matched"] == 0
    assert doc["matched_tickers"] == []
    assert doc["programs"] == []
    assert doc["alert"] is False
    assert "reason" not in doc


def test_observe_matches_and_shapes_hits(monkeypatch):
    doc = m.observe(fetcher=lambda params: {"incentive_programs": [
        _program(series="KXBTC15M", market="KXBTC15M-26DEC01-T100",
                 event="KXBTC15M-26DEC01", reward=12.5, size=7),
    ]}, now=1_700_000_001)
    assert doc["total_programs"] == 1
    assert doc["matched"] == 1
    assert doc["matched_tickers"] == ["KXBTC15M-26DEC01-T100"]
    assert doc["alert"] is True
    assert "INCRYPTO15M" in doc["reason"] and "1 incentive program" in doc["reason"]
    hit = doc["programs"][0]
    assert set(hit) == {"series", "market_ticker", "series_ticker",
                       "period_reward", "target_size_fp"}
    assert hit["series"] == "KXBTC15M"
    assert hit["period_reward"] == 12.5
    assert hit["target_size_fp"] == 7


def test_observe_match_falls_back_to_market_then_event_ticker(monkeypatch):
    doc = m.observe(fetcher=lambda params: {"incentive_programs": [
        _program(market="KXDOGE15M-26DEC01-T5"),
        _program(event="KXHYPE15M-26DEC02"),
        _program(series="KXETH15M", market="OTHER-1", event="OTHER-2"),
    ]}, now=0)
    assert doc["matched"] == 3
    assert doc["programs"][0]["series"] == "KXDOGE15M"
    assert doc["programs"][1]["series"] == "KXHYPE15M"
    # series_ticker wins over the market/event tokens
    assert doc["programs"][2]["series"] == "KXETH15M"


def test_observe_counts_unmatched_programs_but_not_matched(monkeypatch):
    doc = m.observe(fetcher=lambda params: {"incentive_programs": [
        _program(series="KXEIACRUDEW"),
        _program(series="KXBTC15M"),
    ]}, now=0)
    assert doc["total_programs"] == 2
    assert doc["matched"] == 1
    assert len(doc["programs"]) == 1


def test_observe_none_programs_page(monkeypatch):
    doc = m.observe(fetcher=lambda params: None, now=0)
    assert doc["total_programs"] == 0 and doc["matched"] == 0
    assert doc["alert"] is False and "reason" not in doc


def test_observe_missing_keys_yield_none_fields_not_raises(monkeypatch):
    doc = m.observe(fetcher=lambda params: {"incentive_programs": [{}]}, now=0)
    assert doc["matched"] == 0
    assert doc["total_programs"] == 1


# --- run ---------------------------------------------------------------------


def test_run_appends_sorted_json_lines_and_creates_dirs(tmp_path):
    out = tmp_path / "a" / "b" / "programs.jsonl"
    fetcher = lambda params: {"incentive_programs": [_program(series="KXBTC15M")]}
    d1 = m.run(fetcher=fetcher, now=100, out_path=str(out))
    d2 = m.run(fetcher=fetcher, now=200, out_path=str(out))
    lines = out.read_text().splitlines()
    assert len(lines) == 2
    for line, doc in zip(lines, (d1, d2)):
        assert json.loads(line) == doc
        assert list(json.loads(line).keys()) == sorted(json.loads(line).keys())
    assert d1["ts"] == 100 and d2["ts"] == 200
    assert d1["alert"] is True


def test_run_out_path_none_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "DEFAULT_OUT", str(tmp_path / "default.jsonl"))
    doc = m.run(fetcher=lambda params: {"incentive_programs": []},
               now=0, out_path=None)
    assert doc["total_programs"] == 0
    assert list(tmp_path.iterdir()) == []


def test_run_returns_observe_doc_unchanged(tmp_path):
    fetcher = lambda params: {"incentive_programs": [_program(series="KXBTC15M")]}
    doc = m.run(fetcher=fetcher, now=7, out_path=str(tmp_path / "x.jsonl"))
    direct = m.observe(fetcher=fetcher, now=7)
    assert doc == direct


# --- fetch -------------------------------------------------------------------


def test_fetch_builds_url_ua_and_timeout(monkeypatch):
    captured = {}

    class Resp:
        def read(self):
            return b'{"incentive_programs": []}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["ua"] = req.get_header("User-agent")
        captured["timeout"] = timeout
        return Resp()

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    assert m.fetch({"status": "active", "limit": 10000}) == {"incentive_programs": []}
    assert captured["url"].startswith(m.ENDPOINT + "?")
    assert captured["ua"] == "hydrogenbot-incentive-monitor/1"
    assert captured["timeout"] == 60
    assert "status=active" in captured["url"]
    assert "limit=10000" in captured["url"]


def test_fetch_no_params_has_no_query(monkeypatch):
    captured = {}

    class Resp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        return Resp()

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    assert m.fetch(None) == {}
    assert captured["url"] == m.ENDPOINT


def test_fetch_wraps_http_error_in_runtimeerror(monkeypatch):
    err = urllib.error.HTTPError(m.ENDPOINT, 502, "Bad Gateway", {},
                                io.BytesIO(b"upstream down"))
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(err))
    with pytest.raises(RuntimeError) as ei:
        m.fetch(None)
    assert str(ei.value).startswith("HTTP 502:")
    assert "upstream down" in str(ei.value)


def test_fetch_propagates_non_http_errors_loud(monkeypatch):
    def boom(*a, **k):
        raise OSError("dns")

    monkeypatch.setattr(m.urllib.request, "urlopen", boom)
    with pytest.raises(OSError):
        m.fetch(None)


def test_fetch_propagates_bad_json(monkeypatch):
    class Resp:
        def read(self):
            return b"not json"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(m.urllib.request, "urlopen",
                        lambda req, timeout=None: Resp())
    with pytest.raises(json.JSONDecodeError):
        m.fetch(None)


# --- main --------------------------------------------------------------------


def test_main_prints_single_json_object_and_returns_0(monkeypatch, capsys):
    doc = {"ts": 1, "total_programs": 0, "matched": 0, "alert": False,
           "watchlist": [], "matched_tickers": [], "programs": []}

    def fake_run(**kwargs):
        return doc

    monkeypatch.setattr(m, "run", fake_run)
    assert m.main([]) == 0
    out = capsys.readouterr().out.strip()
    parsed = json.loads(out)  # exactly one JSON object, nothing else on stdout
    assert parsed["job"] == "incentive-monitor"
    assert parsed["alert"] is False
    assert parsed["total_programs"] == 0


def test_main_prints_alert_and_returns_1_on_error(monkeypatch, capsys):
    def boom(**kwargs):
        raise RuntimeError("HTTP 500: kaput")

    monkeypatch.setattr(m, "run", boom)
    assert m.main([]) == 1
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["alert"] is True
    assert parsed["job"] == "incentive-monitor"
    assert parsed["error"].startswith("UNREADABLE")


def test_main_dash_out_means_stdout_only(monkeypatch):
    seen = {}

    def fake_run(**kwargs):
        seen["out_path"] = kwargs.get("out_path")
        return {"ts": 0, "total_programs": 0, "matched": 0, "alert": False,
                "watchlist": [], "matched_tickers": [], "programs": []}

    monkeypatch.setattr(m, "run", fake_run)
    assert m.main(["--out", "-"]) == 0
    assert seen["out_path"] is None


def test_main_default_out_is_the_durable_default(monkeypatch):
    seen = {}

    def fake_run(**kwargs):
        seen["out_path"] = kwargs.get("out_path")
        return {"ts": 0, "total_programs": 0, "matched": 0, "alert": False,
                "watchlist": [], "matched_tickers": [], "programs": []}

    monkeypatch.setattr(m, "run", fake_run)
    assert m.main([]) == 0
    assert seen["out_path"] == m.DEFAULT_OUT


def test_main_explicit_out_passes_through(monkeypatch, tmp_path):
    seen = {}

    def fake_run(**kwargs):
        seen["out_path"] = kwargs.get("out_path")
        return {"ts": 0, "total_programs": 0, "matched": 0, "alert": False,
                "watchlist": [], "matched_tickers": [], "programs": []}

    monkeypatch.setattr(m, "run", fake_run)
    target = tmp_path / "custom.jsonl"
    assert m.main(["--out", str(target)]) == 0
    assert seen["out_path"] == str(target)