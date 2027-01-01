"""GAP63-24: unit tests for binance_feed.py public symbols not yet referenced
by tests - get_klines_range and stream_trades.

Covers: Binance forward pagination (cursor after newest, per-request cap, short
page stop, empty-page stop, non-advancing stall bounded), the get_klines_range
delegation contract (URL/limit/forward/params builder), and the live trade
stream (parsed float yields, malformed-message skipping, transient-disconnect
reconnect, max-retries give-up, exponential backoff growth + 60c cap, and
CancelledError re-raise).

DRY only: the Binance REST/WS clients are replaced by fakes; no live network,
keys or services. Pure/mocked fixtures only.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import binance_feed as bf  # noqa: E402  repo-root module; import has no network side effect


# ---------------------------------------------------------------- get_klines_range

def test_get_klines_range_delegates_to_forward_paginated_binance(monkeypatch):
    captured = {}

    def fake_paginated(url, params_builder, start_ms, end_ms, timeout,
                       limit_per_req=1000, reverse_results=False, forward=False):
        captured.update(url=url, params_builder=params_builder, start=start_ms,
                        end=end_ms, timeout=timeout, limit=limit_per_req,
                        reverse=reverse_results, forward=forward)
        return [[1000, "1", "2", "3", "4", "5"]]

    monkeypatch.setattr(bf, "_fetch_klines_paginated", fake_paginated)
    out = bf.get_klines_range("BTCUSDT", 1000, 2000, interval="5m", timeout=7)
    assert out == [[1000, "1", "2", "3", "4", "5"]]
    assert captured["url"] == bf.BINANCE_REST + "/klines"
    # Binance needs forward=true (cursor is startTime); never reversed.
    assert captured["forward"] is True and captured["reverse"] is False
    assert captured["limit"] == 1000
    assert (captured["start"], captured["end"], captured["timeout"]) == (1000, 2000, 7)
    # the params builder builds Binance startTime/endTime/limit for the cursor
    assert captured["params_builder"](5000, 1000, 2000) == {
        "symbol": "BTCUSDT", "interval": "5m",
        "startTime": 5000, "endTime": 2000, "limit": 1000,
    }


class _FakeResp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class _FakeSession:
    def __init__(self, pages, fail_on=None):
        self.pages = list(pages)
        self.fail_on = fail_on
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        if self.fail_on is not None and len(self.calls) > self.fail_on:
            raise RuntimeError("session down")
        if not self.pages:
            raise RuntimeError("no pages left")
        return _FakeResp(self.pages.pop(0))


def _klines(n, start=0, step=60000):
    return [[start + i * step, "1", "1", "1", "1", "1"] for i in range(n)]


def test_get_klines_range_single_short_page_is_one_call(monkeypatch):
    page = _klines(5)
    session = _FakeSession([page])
    monkeypatch.setattr(bf, "_session", session)
    assert bf.get_klines_range("BTCUSDT", 0, 10**12) == page
    assert len(session.calls) == 1


def test_get_klines_range_paginates_forward_and_concatenates(monkeypatch):
    page1 = _klines(1000)                    # exactly the per-request cap -> continue
    page2 = _klines(2, start=1000 * 60000)   # short page -> stop
    session = _FakeSession([page1, page2])
    monkeypatch.setattr(bf, "_session", session)
    out = bf.get_klines_range("BTCUSDT", 0, 10**12)
    assert out == page1 + page2
    assert len(session.calls) == 2
    # the second request starts after the newest candle of the first page
    assert session.calls[1]["startTime"] == page1[-1][0] + 1
    assert session.calls[0]["endTime"] == 10**12
    assert session.calls[0]["limit"] == 1000


def test_get_klines_range_stops_on_empty_page(monkeypatch):
    session = _FakeSession([[], _klines(3)])
    monkeypatch.setattr(bf, "_session", session)
    assert bf.get_klines_range("BTCUSDT", 0, 10**12) == []
    assert len(session.calls) == 1


def test_get_klines_range_returns_none_when_the_session_raises(monkeypatch):
    session = _FakeSession([], fail_on=0)
    monkeypatch.setattr(bf, "_session", session)
    assert bf.get_klines_range("BTCUSDT", 0, 10**12) is None


def test_get_klines_range_stalls_are_bounded(monkeypatch):
    # A page that does not advance the cursor must not spin forever: the loop
    # breaks after appending it, so the call terminates with 2 calls.
    page = _klines(1000)
    session = _FakeSession([page, page])   # second page repeats the same timestamps
    monkeypatch.setattr(bf, "_session", session)
    out = bf.get_klines_range("BTCUSDT", 0, 10**12)
    assert out == page + page
    assert len(session.calls) == 2


# ------------------------------------------------------------------- stream_trades

class _FakeWS:
    def __init__(self, messages, exc_after=None, exc=None):
        self._msgs = list(messages)
        self._exc_after = exc_after
        self._exc = exc if exc is not None else RuntimeError("dropped")
        self._sent = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._msgs:
            m = self._msgs.pop(0)
            self._sent += 1
            if self._exc_after is not None and self._sent > self._exc_after:
                raise self._exc
            return m
        if self._exc_after is not None and self._sent >= self._exc_after:
            raise self._exc
        raise StopAsyncIteration


def _fake_websockets(specs):
    """specs: list of dicts {messages, exc_after, exc} OR an Exception (connect raises).

    Returns (connect, state) where state['n'] is the connect() call count and
    state['urls'] the URLs requested.
    """
    state = {"n": 0, "urls": []}

    def connect(url, **kw):
        state["n"] += 1
        state["urls"].append(url)
        i = state["n"] - 1
        if i >= len(specs):
            raise RuntimeError("no more specs")
        spec = specs[i]
        if isinstance(spec, BaseException):
            raise spec
        return _FakeWS(spec.get("messages", []), spec.get("exc_after"), spec.get("exc"))

    return connect, state


def _run_stream(monkeypatch, specs, max_retries=None, collect_n=None):
    sleeps = []

    async def fake_sleep(d):
        sleeps.append(d)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    if max_retries is not None:
        monkeypatch.setattr(bf, "_STREAM_TRADES_MAX_RETRIES", max_retries)
    connect, state = _fake_websockets(specs)
    monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=connect))

    async def drive():
        out = []
        gen = bf.stream_trades("btcusdt")
        try:
            async for v in gen:
                out.append(v)
                if collect_n is not None and len(out) >= collect_n:
                    break
        finally:
            aclose = getattr(gen, "aclose", None)
            if aclose is not None:
                await aclose()
        return out, state["n"], sleeps, state["urls"]

    return asyncio.run(drive())


def test_stream_trades_yields_prices_and_skips_malformed(monkeypatch):
    out, calls, sleeps, urls = _run_stream(
        monkeypatch,
        [{"messages": ['{"p":"10.5"}', "not json", '{"q":"x"}',
                       '{"p":null}', '{"p":"abc"}', '{"p":2}']}],
        collect_n=2,
    )
    assert out == [10.5, 2.0]          # floats, malformed skipped
    assert calls == 1                  # one connection, no reconnect
    assert sleeps == []
    assert urls == [f"{bf.BINANCE_WS}/btcusdt@trade"]


def test_stream_trades_reconnects_after_a_transient_disconnect(monkeypatch):
    out, calls, sleeps, _ = _run_stream(
        monkeypatch,
        [{"messages": ['{"p":"1"}'], "exc_after": 1, "exc": RuntimeError("drop")},
         {"messages": ['{"p":"2"}']}],
        collect_n=2,
    )
    assert out == [1.0, 2.0]
    assert calls == 2
    assert sleeps == [1]               # one backoff before the retry


def test_stream_trades_gives_up_after_max_retries(monkeypatch):
    out, calls, sleeps, _ = _run_stream(
        monkeypatch, [RuntimeError("down")], max_retries=2, collect_n=None,
    )
    assert out == []
    assert calls == 2                  # attempt 1 (retry 1), attempt 2 gives up
    assert sleeps == [1]


def test_stream_trades_backoff_grows_and_caps_at_60(monkeypatch):
    specs = [RuntimeError("down")] * 8 + [{"messages": ['{"p":"9"}']}]
    out, calls, sleeps, _ = _run_stream(monkeypatch, specs, max_retries=100, collect_n=1)
    assert out == [9.0]
    assert calls == 9
    assert sleeps == [1, 2, 4, 8, 16, 32, 60, 60]   # caps at 60


def test_stream_trades_re_raises_cancelled_error(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "websockets",
        types.SimpleNamespace(
            connect=lambda *a, **k: _FakeWS([], exc_after=0, exc=asyncio.CancelledError())),
    )

    async def drive():
        gen = bf.stream_trades("btcusdt")
        with pytest.raises(asyncio.CancelledError):
            await gen.__anext__()

    asyncio.run(drive())