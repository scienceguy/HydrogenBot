"""Tests for tools/discovery_guard.py.

Each test pins one published invariant, because the guard's whole value is that
it obeys them: a 404 must never trip the breaker, a breaker must be scoped to one
endpoint, and a cached NOT-FOUND must be answered without a network call.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from discovery_guard import DiscoveryGuard  # noqa: E402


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
    assert g.summary()["open"] == ["/v1/markets/gone"], g.summary()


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