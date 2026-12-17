"""Regression tests for Binance WebSocket endpoint construction."""

from types import SimpleNamespace

import binance_feed


def test_combined_feed_uses_stream_path_for_raw_ws_base(monkeypatch):
    """Combined subscriptions require /stream, not the raw /ws path."""
    attempted = []

    def stop_after_url(url):
        attempted.append(url)
        raise RuntimeError("stop after capturing URL")

    monkeypatch.setattr(
        binance_feed, "BINANCE_WS", "wss://data-stream.binance.vision/ws"
    )
    monkeypatch.setattr(binance_feed, "_binance_ws_async", stop_after_url)
    monkeypatch.setattr(binance_feed, "_BINANCE_WS_MAX_RETRIES", 1)
    monkeypatch.setattr(
        binance_feed.asyncio,
        "new_event_loop",
        lambda: SimpleNamespace(run_until_complete=None),
    )
    monkeypatch.setattr(binance_feed.asyncio, "set_event_loop", lambda loop: None)

    binance_feed._binance_ws_loop(["BTCUSDT"])

    assert attempted == [
        "wss://data-stream.binance.vision/stream?streams="
        "btcusdt@bookTicker/btcusdt@aggTrade"
    ]


def test_klines_unquoted_fx_commodity_series_are_skipped(monkeypatch):
    """Money-path request hygiene: get_klines must not issue a request for a
    symbol no crypto venue quotes.

    Measured 2026-12-17: the universe's FX/commodity series (EURUSD,
    PALLADIUM, COPPER, ...) produced 14 series x 3 venues of HTTP 400/404
    warnings per cycle from the klines path. They are now skipped before any
    request; the alias map still applies (GOLD -> PAXGUSDT).
    """
    calls = []
    monkeypatch.setattr(
        binance_feed, "requests",
        SimpleNamespace(get=lambda *a, **k: calls.append((a, k)) or (_ for _ in ()).throw(AssertionError("must not request"))),
    )
    for unquoted in ("EURUSDUSDT", "PALLADIUMUSDT", "SILVERUSDT", "USDMXNUSDT"):
        assert binance_feed.get_klines(unquoted, "1m", 5) is None
    assert calls == [], "no HTTP request may be issued for an unquoted series"
    # the alias map still routes gold to its Binance token pair
    assert binance_feed._klines_symbol("GOLDUSDT") == "PAXGUSDT"
    assert binance_feed._klines_symbol("BTCUSDT") == "BTCUSDT"
    assert binance_feed._klines_symbol("SILVERUSDT") is None
    # and the multi-venue path skips early rather than burning three calls
    assert binance_feed._fetch_klines_multi("PALLADIUM", "1m", 5) is None
