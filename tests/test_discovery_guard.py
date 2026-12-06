"""Tests for tools/discovery_guard.py.

Each test pins one published invariant, because the guard's whole value is that
it obeys them: a 404 must never trip the breaker, a breaker must be scoped to one
endpoint, and a cached NOT-FOUND must be answered without a network call.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from discovery_guard import THROTTLE_MAX_S, DiscoveryGuard  # noqa: E402


def _g(tmp_path, **kw):
    return DiscoveryGuard(state_path=tmp_path / "guard.json", **kw)


def test_a_404_is_cached_and_not_repaid_for(tmp_path):
    """The measured defect: every guessed slug cost a full request. After the
    first 404 the same path is answered from cache with no request at all."""
    g = _g(tmp_path)
    p = "/v1/markets/cpcsol-sol-above-hr-2026-12-05-2300z-53/bbo"
    assert g.allow(p)[0] is True
    g.record(p, "not_found")
    allowed, why = g.allow(p)
    assert allowed is False and why == "cached_not_found"


def test_a_404_never_trips_the_breaker(tmp_path):
    """Invariant 2: outcome classification reflects dependency health, not
    business errors. A thousand 404s must leave the breaker closed."""
    g = _g(tmp_path)
    for i in range(20):
        p = "/v1/markets/slug-%d/bbo" % i
        g.allow(p)
        g.record(p, "not_found")
    s = g.summary()
    assert s["open"] == [], s
    assert s["cached_not_found"] == 20
    # and a real call still flows
    assert g.allow("/v1/search?query=SOL")[0] is True


def test_a_dependency_failure_does_trip_it(tmp_path):
    g = _g(tmp_path, failure_threshold=3, min_sample=3)
    p = "/v1/markets/real/book"
    for _ in range(3):
        assert g.allow(p)[0] is True
        g.record(p, "failure")
    # An open breaker admits exactly ONE bounded probe (invariant 4), then rejects.
    a1, why1 = g.allow(p)
    assert a1 is True and "probe" in why1, (a1, why1)
    a2, why2 = g.allow(p)
    assert a2 is False and "probe_in_flight" in why2, (a2, why2)
    assert g.summary()["open"], g.summary()


def test_a_breaker_cannot_suppress_an_unrelated_endpoint(tmp_path):
    """Invariant 1: the blast-radius rule. The dead strike family opens; the
    search endpoint that actually works must still flow."""
    g = _g(tmp_path, failure_threshold=2, min_sample=2)
    dead = "/v1/markets/gone/book"
    for _ in range(2):
        g.allow(dead)
        g.record(dead, "failure")
    # consume this endpoint's single probe, then confirm it is closed to ordinary calls
    g.allow(dead)
    assert g.allow(dead)[0] is False
    assert g.allow("/v1/search?query=SOL")[0] is True, (
        "one failing endpoint blocked a healthy one - the blast-radius invariant")
    # The breaker key is the ENDPOINT FAMILY (/v1/markets), not the slug: the
    # venue's own rate-limit doc (docs.polymarket.us/trader-guide/rate-limits,
    # fetched 2026-12-06) says GetBBO and GetOrderBook "have shared endpoint
    # limits" that apply before any per-firm limit - a shared limit is ONE
    # dependency, so a per-slug key accumulated failures in isolation while the
    # shared bucket was the thing actually throttling us and the breaker could
    # never open on the endpoint that was failing.
    assert g.summary()["open"] == ["/v1/markets"], g.summary()


def test_the_breaker_is_scoped_to_the_shared_endpoint_family(tmp_path):
    """Two different slugs on the same endpoint family share ONE breaker, and a
    DIFFERENT family keeps its own."""
    g = _g(tmp_path, failure_threshold=2, min_sample=2, cooldown_s=3600.0)
    a = "/v1/markets/cpc-btc-above-hr-2026-12-06-0200z-45500/bbo"
    b = "/v1/markets/cpc-btc-above-hr-2026-12-06-0200z-45600/bbo"
    for p in (a, b, a):
        g.allow(p)
        g.record(p, "failure")
    # endpoint family is closed to ordinary calls even for a slug never probed
    g.allow(b)                                   # consume the family's single probe
    assert g.allow(b)[0] is False, g.summary()
    assert g.key_for(a) == g.key_for(b) == "/v1/markets"
    # a query string is a parameter, not a new endpoint family
    assert g.key_for("/v1/search?query=BTC") == "/v1/search"
    assert g.key_for("/v1/search?query=ETH") == "/v1/search"
    assert g.key_for("/v1/search?query=BTC") != g.key_for(a)
    # ...and the negative cache is still per FULL PATH: a bad strike is cached
    # for that strike alone, never for its family
    g2 = _g(tmp_path)
    g2.allow(a)
    g2.record(a, "not_found")
    assert g2.allow(a)[0] is False and g2.allow(b)[0] is True


def test_open_admits_no_ordinary_calls_but_one_probe(tmp_path):
    """Invariant 4: open admits no ordinary calls; probes are explicitly bounded."""
    g = _g(tmp_path, failure_threshold=2, min_sample=2, cooldown_s=3600.0)
    p = "/v1/markets/real/book"
    for _ in range(2):
        g.allow(p)
        g.record(p, "failure")
    a1, why1 = g.allow(p)
    assert a1 is True and "probe" in why1, (a1, why1)
    a2, why2 = g.allow(p)
    assert a2 is False and "probe_in_flight" in why2, (a2, why2)


def test_the_breaker_recovers_after_the_cooldown(tmp_path):
    g = _g(tmp_path, failure_threshold=1, min_sample=1, cooldown_s=0.0)
    p = "/v1/markets/real/book"
    g.allow(p)
    g.record(p, "failure")
    allowed, why = g.allow(p)
    assert allowed is True, (allowed, why)


def test_an_unreadable_state_file_is_not_a_pass(tmp_path):
    """A corrupt guard state must not silently disable the guard."""
    sp = tmp_path / "guard.json"
    sp.write_text("not json")
    g = DiscoveryGuard(state_path=sp)
    assert g.allow("/v1/search?query=SOL")[0] is True
    p = "/v1/markets/x/bbo"
    g.allow(p)
    g.record(p, "not_found")
    assert g.allow(p)[0] is False, "a corrupt state file disabled the negative cache"


def test_a_429_throttles_but_never_trips_the_breaker_nor_the_negative_cache(tmp_path):
    """A 429 is the upstream being HEALTHY and answering (pocketarc, fetched):
    "A 429 (you're being throttled)... mean[s] the upstream is healthy and
    answering. Those belong to rate limiting and your own validation, not the
    breaker." So a long throttle run must not open the breaker, and the slug
    must NOT enter the negative cache - a throttled market is not a dead one."""
    g = _g(tmp_path, failure_threshold=2, min_sample=2, cooldown_s=3600.0)
    p = "/v1/markets/real/bbo"
    for _ in range(5):
        g.allow(p)
        g.record(p, "throttled", retry_after_s=1.0)
    assert g.summary()["open"] == [], "a 429 opened the breaker - it is a rate answer"
    assert g.summary()["throttled"] == ["/v1/markets"], g.summary()
    allowed, why = g.allow(p)
    assert allowed is False and why == "throttled_backoff", (allowed, why)


def test_a_429_honours_retry_after_and_is_clamped(tmp_path):
    """The venue's published 429 remedy (docs.polymarket.us, fetched): "Wait 1
    second before retrying... implement exponential backoff". MDN defines
    Retry-After's `<delay-seconds>` as "a non-negative decimal integer". A
    ceiling of THROTTLE_MAX_S bounds any server that sends an absurd value -
    the short-window family cannot park a cycle on one venue instruction."""
    import time as _t
    g = _g(tmp_path, negative_ttl_s=900.0)
    p = "/v1/markets/real/bbo"
    g.allow(p)
    g.record(p, "throttled", retry_after_s=2.5)
    assert g._ep("/v1/markets")["throttle_until"] > _t.time() + 1.0
    # still inside the window -> blocked
    assert g.allow(p)[0] is False
    # an absurd server value is clamped to THROTTLE_MAX_S, not obeyed verbatim
    g.allow(p)
    g.record(p, "throttled", retry_after_s=99999.0)
    until = g._ep("/v1/markets")["throttle_until"]
    assert until <= _t.time() + THROTTLE_MAX_S + 0.001, until
    # a missing/garbage Retry-After falls back to the published 1-second default
    g.allow(p)
    g.record(p, "throttled", retry_after_s=None)
    assert g._ep("/v1/markets")["throttle_until"] <= _t.time() + THROTTLE_MAX_S
    assert g.allow(p)[0] is False


def test_a_throttled_market_is_not_negatively_cached(tmp_path):
    """The distinction that matters for the ladder: a strike that 429s is NOT a
    strike that 404s. After the throttle window it must be callable again -
    otherwise a rate-limited ladder stops being pollable for the full negative
    TTL, and "caching a transient error for minutes turns a blip into an outage
    of your own making" (designgurus, fetched)."""
    g = _g(tmp_path, negative_ttl_s=900.0)
    p = "/v1/markets/real/bbo"
    g.allow(p)
    g.record(p, "throttled", retry_after_s=0.0)
    assert g.allow(p)[0] is True, "a throttle entered the negative cache"
    g.allow(p)
    g.record(p, "ok")
    assert g.summary()["cached_not_found"] == 0
    assert g.allow(p)[0] is True