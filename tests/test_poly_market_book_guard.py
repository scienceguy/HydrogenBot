"""Tests for the discovery-guard wiring inside polymarket_us_client.get_market_book.

WHY THESE TESTS EXIST (measured, 2026-12-06, from the live poly unit's own
journal over 3h): 4,287 HTTP 200 against 2,002 HTTP 429 - 31.8% of this call
site's requests were rate-limited, across 469 distinct ladder slugs, because the
unit polls BBO for every strike of an hourly ladder. The venue's own rate-limit
doc (docs.polymarket.us/trader-guide/rate-limits, fetched) names that pattern as
an ABUSE pattern ("Requesting the same unchanged data repeatedly", "Automated
retry loops without backoff") that "may result in temporary or permanent
restrictions" on credentials, and its published 429 remedy is "Stop making
requests immediately; Wait 1 second before retrying; implement exponential
backoff".

Each test pins one half of that contract: the guard must be consulted BEFORE a
call (so a known-bad strike is never re-paid for), and a 429 must take a bounded
published backoff rather than a tight retry loop.
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import polymarket_us_client as puc  # noqa: E402


class _Resp:
    def __init__(self, headers=None):
        self.headers = headers or {}


class _StatusExc(Exception):
    """Stands in for the venue SDK's status errors (NotFoundError / RateLimitError)."""

    def __init__(self, status, headers=None):
        super().__init__("status %d" % status)
        self.status_code = status
        self.response = _Resp(headers)


class _Bbo:
    def __init__(self, script):
        """script: list of ('ok', payload) or ('raise', exc)."""
        self.script = list(script)
        self.calls = 0

    def __call__(self, slug):
        self.calls += 1
        kind, payload = self.script[min(self.calls - 1, len(self.script) - 1)]
        if kind == "raise":
            raise payload
        return payload


def _patch_guard(monkeypatch, tmp_path):
    """A real guard over a throwaway state file, and a stubbed client."""
    from discovery_guard import DiscoveryGuard
    guard = DiscoveryGuard(state_path=tmp_path / "guard.json")
    monkeypatch.setattr(puc, "_GUARD", guard)
    monkeypatch.setattr(puc, "_THROTTLE_MAX_S", 8.0)
    monkeypatch.setattr(puc, "_enforce_rate_limit", lambda **kw: None)
    monkeypatch.setattr(puc, "_get_unauth_client",
                        lambda: type("C", (), {"markets": type("M", (), {
                            "bbo": _Bbo([("ok", {"yes_bid": 0.5})]),
                            "book": _Bbo([("ok", {"yes_bid": 0.5})])})()})())
    return guard


def _client_with(bbo_script, book_script=None):
    """A fake client whose bbo/book follow fixed scripts."""
    markets = type("M", (), {"bbo": _Bbo(bbo_script),
                             "book": _Bbo(book_script or [("ok", {"yes_bid": 0.5})])})()
    return type("C", (), {"markets": markets})()


def test_a_cached_not_found_makes_no_network_call(monkeypatch, tmp_path):
    """A strike that already 404'd is answered from the cache - ZERO requests.
    That is the measured defect: every guessed slug cost a full request."""
    guard = _patch_guard(monkeypatch, tmp_path)
    slug = "cpc-btc-above-hr-2026-12-06-0200z-37700"
    path = "/v1/markets/%s/bbo" % slug
    assert guard.allow(path)[0] is True
    guard.record(path, "not_found")

    client = _client_with([("raise", _StatusExc(404))])
    monkeypatch.setattr(puc, "_get_unauth_client", lambda: client)
    puc.get_market_book(slug)
    assert client.markets.bbo.calls == 0, (
        "a cached 404 still paid for a request - the negative cache is bypassed")
    assert client.markets.book.calls == 0


def test_a_429_backs_off_and_gives_up_bounded(monkeypatch, tmp_path):
    """The published remedy: stop, wait 1s, exponential backoff, give up.
    Never a tight retry loop, and the total wait is bounded."""
    _patch_guard(monkeypatch, tmp_path)
    waits = []
    monkeypatch.setattr(time, "sleep", lambda s: waits.append(round(s, 3)))
    # honour the venue's Retry-After on the first 429, then the header stops
    # arriving (a server that sends it once) and the published exponential
    # ladder takes over: 3s (the header), then 2s (2**attempt).
    script = [("raise", _StatusExc(429, {"Retry-After": "3"})),
              ("raise", _StatusExc(429))]
    client = _client_with(script, book_script=[("raise", _StatusExc(429))])
    monkeypatch.setattr(puc, "_get_unauth_client", lambda: client)
    out = puc.get_market_book("cpc-btc-above-hr-2026-12-06-0200z-45500")
    assert out == {}
    # three bbo attempts (the published 1/2/4 ladder), all throttled, then STOP:
    # no .book() call on the same shared endpoint bucket.
    assert client.markets.bbo.calls == 3, client.markets.bbo.calls
    assert client.markets.book.calls == 0, "throttle did not stop the fallback"
    assert waits, "no backoff was taken - a tight retry loop"
    assert waits == [3.0, 2.0], waits
    assert sum(waits) <= 8.0, "backoff exceeded the configured ceiling"


def test_retry_after_zero_still_waits_the_published_floor(monkeypatch, tmp_path):
    """Retry-After: 0 must not bypass the ladder or leave the guard unthrottled."""
    guard = _patch_guard(monkeypatch, tmp_path)
    waits = []
    monkeypatch.setattr(time, "sleep", lambda s: waits.append(round(s, 3)))
    client = _client_with([("raise", _StatusExc(429, {"Retry-After": "0"}))],
                          book_script=[("raise", _StatusExc(429))])
    monkeypatch.setattr(puc, "_get_unauth_client", lambda: client)
    out = puc.get_market_book("cpc-btc-above-hr-2026-12-06-0200z-45650")
    assert out == {}
    assert client.markets.bbo.calls == 3
    assert waits == [1.0, 2.0], waits
    assert "/v1/markets" in guard.summary()["throttled"]
    assert guard.allow("/v1/markets/x/bbo")[0] is False


def test_a_404_is_recorded_as_not_found_not_a_failure(monkeypatch, tmp_path):
    """A 404 is a business outcome, never a dependency failure: it must not
    advance the breaker (the guard's published invariant 2)."""
    guard = _patch_guard(monkeypatch, tmp_path)
    slug = "cpc-eth-above-day-2026-12-06-860"
    monkeypatch.setattr(puc, "_get_unauth_client",
                        lambda: _client_with([("raise", _StatusExc(404))],
                                             book_script=[("raise", _StatusExc(404))]))
    puc.get_market_book(slug)
    path = "/v1/markets/%s/bbo" % slug
    assert guard.allow(path)[0] is False, "the 404 was not negative-cached"
    assert guard.summary()["open"] == [], "a 404 tripped the breaker"


def test_a_healthy_book_is_returned_and_recorded_ok(monkeypatch, tmp_path):
    guard = _patch_guard(monkeypatch, tmp_path)
    monkeypatch.setattr(puc, "_get_unauth_client",
                        lambda: _client_with([("ok", {"yes_bid": 0.42, "yes_ask": 0.45})]))
    out = puc.get_market_book("cpc-btc-above-hr-2026-12-06-0200z-45500")
    assert out["yes_bid"] == 0.42
    assert guard.summary()["open"] == []
    # and a follow-up call is still allowed (an ok clears any throttle)
    assert guard.allow("/v1/markets/cpc-btc-above-hr-2026-12-06-0200z-45500/bbo")[0]


def test_a_throttle_never_opens_the_breaker(monkeypatch, tmp_path):
    """A long run of 429s must not open the breaker: the upstream is healthy and
    answering, and opening would take the whole venue down for a rate answer."""
    guard = _patch_guard(monkeypatch, tmp_path)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(puc, "_get_unauth_client",
                        lambda: _client_with([("raise", _StatusExc(429))],
                                             book_script=[("raise", _StatusExc(429))]))
    for _ in range(4):
        puc.get_market_book("cpc-btc-above-hr-2026-12-06-0200z-45600")
    assert guard.summary()["open"] == [], guard.summary()
    assert guard.summary()["throttled"] == ["/v1/markets"], guard.summary()


def test_a_broken_guard_never_blocks_the_call(monkeypatch, tmp_path):
    """A guard that cannot be imported is a warning, not a wall: the call still
    happens (the original code path, unchanged)."""
    monkeypatch.setattr(puc, "_GUARD", None, raising=False)
    import importlib
    monkeypatch.setattr(puc.sys, "path", ["/nonexistent"] + puc.sys.path)
    # force the lazy import to fail
    monkeypatch.setitem(sys.modules, "discovery_guard", None)
    monkeypatch.setattr(puc, "_enforce_rate_limit", lambda **kw: None)
    client = _client_with([("ok", {"yes_bid": 0.4, "yes_ask": 0.44})])
    monkeypatch.setattr(puc, "_get_unauth_client", lambda: client)
    monkeypatch.setattr(puc, "_GUARD", None)
    # re-trigger the lazy path with a poisoned module lookup
    monkeypatch.setattr(puc, "_guard", lambda: None)
    out = puc.get_market_book("cpc-btc-above-day-2026-12-06-34750")
    assert out["yes_ask"] == 0.44, "a broken guard blocked the call"
    assert client.markets.bbo.calls == 1