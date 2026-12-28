"""Alpha 429 remedies: the per-slug BBO TTL cache and the discovery throttle.

(a) poly_us_trader._bbo_for_slug: a repeat within POLY_BBO_TTL_SECONDS makes
    no venue call, a repeat past it does, a stream-connected slug bypasses
    the cache, and no quote older than the TTL is served.
(b) poly_us_trader.scan_markets: within POLY_DISCOVERY_TTL_SECONDS the cached
    list tree is reused with no list call, past it both lists re-fetch. The
    events path (which carries the near-expiry rows) is TTL-cached for
    POLY_EVENT_SCAN_TTL_SECONDS (A8): within that TTL it makes no venue
    calls, past it both the updown-15m search and the 6-symbol fallback
    re-fetch, while the discovery lists stay cached.
"""
import poly_us_trader
import polymarket_us_client

BBO_TTL = poly_us_trader._BBO_TTL_SECONDS
DISC_TTL = poly_us_trader._DISCOVERY_TTL_SECONDS


class _FakeClock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


def _clear_caches():
    poly_us_trader._bbo_ttl_cache.clear()
    poly_us_trader._discovery_lists_cache.clear()
    poly_us_trader._event_scan_cache.clear()


def _disconnected_stream(monkeypatch):
    class _Stream:
        def is_connected(self):
            return False

        def get_bbo(self, slug):
            return None

    monkeypatch.setattr(poly_us_trader.poly_us_stream, "get_poly_stream",
                        lambda: _Stream())


def _connected_stream(monkeypatch, bid=0.94, ask=0.95):
    class _BBO:
        yes_bid = bid
        yes_ask = ask

    class _Stream:
        def is_connected(self):
            return True

        def get_bbo(self, slug):
            return _BBO()

    monkeypatch.setattr(poly_us_trader.poly_us_stream, "get_poly_stream",
                        lambda: _Stream())


def _counting_book(monkeypatch, bid=0.90, ask=0.91):
    calls = {"n": 0}

    def _get(slug):
        calls["n"] += 1
        return {"marketData": {"bestBid": {"value": str(bid)},
                               "bestAsk": {"value": str(ask)}}}

    monkeypatch.setattr(poly_us_trader.polymarket_us_client,
                        "get_market_book", _get)
    return calls


# == remedy (a): the per-slug BBO TTL cache ==


def test_bbo_repeat_within_ttl_makes_no_venue_call(monkeypatch):
    _clear_caches()
    _disconnected_stream(monkeypatch)
    calls = _counting_book(monkeypatch)
    first = poly_us_trader._bbo_for_slug("slug-a")
    second = poly_us_trader._bbo_for_slug("slug-a")
    assert calls["n"] == 1  # the repeat is served from the cache
    assert first == second == (0.90, 0.91)


def test_bbo_repeat_after_ttl_refetches(monkeypatch):
    _clear_caches()
    _disconnected_stream(monkeypatch)
    clock = _FakeClock()
    monkeypatch.setattr(poly_us_trader.time, "monotonic", clock.monotonic)
    calls = _counting_book(monkeypatch, bid=0.90, ask=0.91)
    poly_us_trader._bbo_for_slug("slug-b")
    clock.t += BBO_TTL + 1.0  # past the TTL
    monkeypatch.setattr(poly_us_trader.polymarket_us_client, "get_market_book",
                        lambda slug: (calls.__setitem__("n", calls["n"] + 1),
                                      {"marketData": {
                                          "bestBid": {"value": "0.80"},
                                          "bestAsk": {"value": "0.81"}}})[1])
    out = poly_us_trader._bbo_for_slug("slug-b")
    assert calls["n"] == 2  # the stale entry was dropped, the venue re-fetched
    assert out == (0.80, 0.81)


def test_stream_connected_slug_bypasses_cache(monkeypatch):
    _clear_caches()
    # Prime the REST cache while the stream is down...
    _disconnected_stream(monkeypatch)
    calls = _counting_book(monkeypatch, bid=0.90, ask=0.91)
    poly_us_trader._bbo_for_slug("slug-c")
    assert calls["n"] == 1
    # ...then connect a stream with a different quote: the stream wins and
    # the cache is neither consulted nor refreshed.
    _connected_stream(monkeypatch, bid=0.94, ask=0.95)
    assert poly_us_trader._bbo_for_slug("slug-c") == (0.94, 0.95)
    assert calls["n"] == 1  # no REST call while the stream serves the slug


def test_cache_never_serves_quote_older_than_ttl(monkeypatch):
    _clear_caches()
    _disconnected_stream(monkeypatch)
    clock = _FakeClock()
    monkeypatch.setattr(poly_us_trader.time, "monotonic", clock.monotonic)
    poly_us_trader._bbo_ttl_put("slug-d", (0.90, 0.91))
    assert poly_us_trader._bbo_ttl_get("slug-d") == (0.90, 0.91)
    clock.t += BBO_TTL + 0.001
    assert poly_us_trader._bbo_ttl_get("slug-d") is None  # aged out on read
    assert "slug-d" not in poly_us_trader._bbo_ttl_cache


def test_failed_rest_is_not_negatively_cached(monkeypatch):
    """A 429 or unreadable book leaves the cache empty so the next call retries."""
    _clear_caches()
    _disconnected_stream(monkeypatch)
    calls = _counting_book(monkeypatch)

    def _boom(slug):
        calls["n"] += 1
        raise RuntimeError("429 rate limited")

    monkeypatch.setattr(poly_us_trader.polymarket_us_client,
                        "get_market_book", _boom)
    assert poly_us_trader._bbo_for_slug("slug-e") == (None, None)
    assert poly_us_trader._bbo_for_slug("slug-e") == (None, None)
    assert calls["n"] == 2  # failures are never cached for the TTL
    assert poly_us_trader._bbo_ttl_cache == {}


# == remedy (b): the discovery-list throttle ==


class _FakeClient:
    """Serves the /v1/markets pages from a fixed tree; counts list GETs."""

    def __init__(self, rows):
        self.rows = rows
        self.list_calls = 0

    def get(self, path, query=None, authenticated=False):
        if path == "/v1/markets":
            self.list_calls += 1
            limit = int((query or {}).get("limit", 100))
            offset = int((query or {}).get("offset", 0))
            page = self.rows[offset:offset + limit]
            return {"markets": page}
        raise AssertionError("unexpected path %r" % path)


def _trader_with(rows):
    t = poly_us_trader.PolyUSPaperTrader.__new__(poly_us_trader.PolyUSPaperTrader)
    t.client = _FakeClient(rows)
    return t


def _rows(n=3):
    return [{"slug": "cpc-btc-fake-%d" % i, "endDate": "2026-12-06T00:00:00Z"}
            for i in range(n)]


def test_discovery_ttl_reuses_tree_with_no_list_call(monkeypatch):
    _clear_caches()
    t = _trader_with(_rows())
    monkeypatch.setattr(polymarket_us_client, "search_events",
                        lambda symbol: [])
    first = t.scan_markets()
    calls_after_first = t.client.list_calls
    assert calls_after_first == 2  # one page per list: crypto + general
    second = t.scan_markets()
    assert t.client.list_calls == calls_after_first  # TTL hit: no list call
    assert first == second  # the cached tree is reused


def test_discovery_past_ttl_refetches_both_lists(monkeypatch):
    _clear_caches()
    clock = _FakeClock()
    monkeypatch.setattr(poly_us_trader.time, "monotonic", clock.monotonic)
    t = _trader_with(_rows())
    monkeypatch.setattr(polymarket_us_client, "search_events",
                        lambda symbol: [])
    t.scan_markets()
    calls_after_first = t.client.list_calls
    clock.t += DISC_TTL + 1.0
    t.scan_markets()
    assert t.client.list_calls == calls_after_first * 2  # both lists re-fetch


def test_events_path_respects_event_scan_ttl(monkeypatch):
    """A8 deliberately TTL-caches the event scan (60s). Within the TTL the
    events path makes no venue calls; past it both the updown-15m search and
    the 6-symbol fallback re-fetch, while the discovery lists stay cached
    (event TTL < discovery TTL)."""
    _clear_caches()
    clock = _FakeClock()
    monkeypatch.setattr(poly_us_trader.time, "monotonic", clock.monotonic)
    t = _trader_with(_rows())
    ev_calls = {"search": 0, "detail": 0}

    def _search(symbol):
        ev_calls["search"] += 1
        return [{"slug": "cpc-btc-updown-1d-2026-12-06-2200z"}]

    def _detail(slug):
        ev_calls["detail"] += 1
        return {"event": {"markets": [
            {"slug": "cpc-btc-near-expiry-1", "endDate": "2026-12-06T00:05:00Z"}]}}

    monkeypatch.setattr(polymarket_us_client, "search_events", _search)
    monkeypatch.setattr(polymarket_us_client, "get_event_by_slug", _detail)
    # First scan: 7 searches (1 updown-15m + 6 symbols) and 6 details (the
    # updown-15m slug is not an updown-15m slug, so no detail there; each
    # fallback symbol fetches one detail).
    t.scan_markets()
    assert ev_calls["search"] == 7
    assert ev_calls["detail"] == 6
    calls_after_first = t.client.list_calls
    # Near-expiry market surfaced.
    tree = t.scan_markets()
    assert any(m["slug"] == "cpc-btc-near-expiry-1" for m in tree)
    # 4 repeats within the TTL: no new search/detail calls, near-expiry still
    # present, discovery lists stay throttled.
    for _ in range(4):
        tree = t.scan_markets()
        assert any(m["slug"] == "cpc-btc-near-expiry-1" for m in tree)
    assert ev_calls["search"] == 7
    assert ev_calls["detail"] == 6
    assert t.client.list_calls == calls_after_first
    # Advance past the event-scan TTL: a single refetch happens.
    clock.t += poly_us_trader._EVENT_SCAN_TTL_SECONDS + 1.0
    t.scan_markets()
    assert ev_calls["search"] == 14
    assert ev_calls["detail"] == 12
    # Discovery lists stay cached (event TTL < discovery TTL).
    assert t.client.list_calls == calls_after_first