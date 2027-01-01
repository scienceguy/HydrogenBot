#!/usr/bin/env python3
"""GAP102-05: polymarket_us_client.py - edge coverage beyond
tests/test_polymarket_us_client.py (29 tests, SDK-level success paths).

Extends the existing suite with the edges it leaves open for the six named
symbols:

PolymarketAPIError / PolymarketOrderAmbiguous: the ambiguous-create subclass
  relationship (existing test only checks the base class is an Exception).
reload_credentials: clears all four caches (client, creds, unauth client,
  events client) and then allows a fresh client to be built from env creds.
get_market_by_slug: passes the slug through UNQUOTED into
  /v1/market/slug/{slug} (current behavior for a slug containing "/") and
  PROPAGATES venue exceptions instead of returning {} (the public-by-slug
  path has no try/except, unlike get_market_book/settlement).
get_market_book: 404 -> {} with no fallback; the 429 ladder (1s/2s/4s, floored
  by Retry-After, capped) then success; 429 exhaustion -> {} with NO .book()
  fallback; non-429 on .bbo() -> .book() fallback; both failing -> {};
  non-dict non-model result -> {}; model_dump() conversion; guard deny -> {}
  with no network call; the reads lane is actually enforced.
get_market_settlement: object-with-.settlement attribute; dict without a
  settlement key -> None; int settlement float-cast; a BARE exception (no
  "404"/"not found"/"not settled" text) still returns None and never raises;
  the unauthenticated client is used when _get_client() is None.

CURRENT BEHAVIOR (pinned, not desired contracts): get_market_by_slug does not
URL-quote the slug, and it propagates exceptions; get_market_settlement
discriminates 404-only by message text, but every branch returns None so the
observable contract is "never raises". get_market_book never raises: all
failure modes collapse to {}.

DRY-only: pure/mocked fixtures, no network/keys/services/prod edits. ASCII-only.
"""

from __future__ import annotations

import types

import pytest

pytest.importorskip("polymarket_us")

import polymarket_us_client as p  # noqa: E402


# ---------------------------------------------------------------------------
# helpers / fixtures
# ---------------------------------------------------------------------------


def _book_client(bbo_fn, book_fn=None):
    """A fake SDK client exposing markets.bbo / markets.book (the seam the
    module uses: client.markets.bbo(slug) / client.markets.book(slug))."""
    def book_default(slug):
        raise AssertionError("book fallback must not be called")
    return types.SimpleNamespace(
        markets=types.SimpleNamespace(
            bbo=bbo_fn,
            book=book_fn or book_default,
        )
    )


def _exc(status, msg="err"):
    e = Exception(msg)
    e.status_code = status
    return e


@pytest.fixture(autouse=True)
def _fast_and_unguarded(monkeypatch):
    # No real pacing/sleep, no discovery guard (test determinism); each test
    # that needs a guard or a rate-limit assertion re-patches these.
    monkeypatch.setattr(p, "_enforce_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(p, "_guard", lambda: None)
    monkeypatch.setattr(p.time, "sleep", lambda s: None)
    # Isolate the credential caches between tests.
    monkeypatch.setattr(p, "_cached_client", None)
    monkeypatch.setattr(p, "_cached_creds", ("", ""))
    monkeypatch.setattr(p, "_cached_unauth_client", None)
    monkeypatch.setattr(p, "_cached_events_unauth_client", None)


# ---------------------------------------------------------------------------
# PolymarketAPIError / PolymarketOrderAmbiguous
# ---------------------------------------------------------------------------


class TestExceptionTypes:
    def test_order_ambiguous_subclasses_api_error(self):
        # The ambiguous-create type MUST be catchable as PolymarketAPIError.
        assert issubclass(p.PolymarketOrderAmbiguous, p.PolymarketAPIError)
        err = p.PolymarketOrderAmbiguous("create may have been accepted")
        assert isinstance(err, p.PolymarketAPIError)
        assert str(err) == "create may have been accepted"
        with pytest.raises(p.PolymarketAPIError):
            raise p.PolymarketOrderAmbiguous("x")


# ---------------------------------------------------------------------------
# reload_credentials
# ---------------------------------------------------------------------------


class TestReloadCredentials:
    def test_reload_clears_all_four_caches(self, monkeypatch):
        monkeypatch.setattr(p, "_cached_client", object())
        monkeypatch.setattr(p, "_cached_creds", ("kid", "secret"))
        monkeypatch.setattr(p, "_cached_unauth_client", object())
        monkeypatch.setattr(p, "_cached_events_unauth_client", object())

        p.reload_credentials()

        assert p._cached_client is None
        assert p._cached_creds == ("", "")
        assert p._cached_unauth_client is None
        assert p._cached_events_unauth_client is None

    def test_reload_allows_client_recreation_from_env(self, monkeypatch):
        created = []

        class FakeClient:
            def __init__(self, key_id="", secret_key="", **kwargs):
                self.key_id = key_id
                self.secret_key = secret_key
                created.append(self)

        monkeypatch.setattr(p, "PolymarketUS", FakeClient)
        # config globals are empty in the test env; force the ENV path.
        monkeypatch.setattr(p, "POLYMARKET_KEY_ID", "")
        monkeypatch.setattr(p, "POLYMARKET_SECRET_KEY", "")
        monkeypatch.setenv("POLYMARKET_KEY_ID", "kid-1234567890abcdef")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "sek-1234567890abcdef")

        p.reload_credentials()
        client = p._get_client()

        assert client is not None
        assert len(created) == 1
        assert client.key_id == "kid-1234567890abcdef"
        assert client.secret_key == "sek-1234567890abcdef"


# ---------------------------------------------------------------------------
# get_market_by_slug
# ---------------------------------------------------------------------------


class TestGetMarketBySlug:
    def _client_returning(self, ret=None, exc=None):
        rec = {}

        class C:
            def get(self, path, authenticated=False):
                rec["path"] = path
                rec["authenticated"] = authenticated
                if exc is not None:
                    raise exc
                return ret

        return C(), rec

    def test_get_market_by_slug_passes_through_unauthenticated(self, monkeypatch):
        c, rec = self._client_returning(ret={"slug": "s1"})
        monkeypatch.setattr(p, "_get_unauth_client", lambda: c)

        assert p.get_market_by_slug("s1") == {"slug": "s1"}
        assert rec == {"path": "/v1/market/slug/s1", "authenticated": False}

    def test_get_market_by_slug_does_not_quote_slug_slash(self, monkeypatch):
        # CURRENT BEHAVIOR (not a desired contract): the slug is interpolated
        # raw into the path, so a slug containing "/" changes the URL segment
        # count instead of being escaped.
        c, rec = self._client_returning(ret={})
        monkeypatch.setattr(p, "_get_unauth_client", lambda: c)

        p.get_market_by_slug("a/b")

        assert rec["path"] == "/v1/market/slug/a/b"

    def test_get_market_by_slug_propagates_venue_errors(self, monkeypatch):
        # Unlike get_market_book/settlement, the by-slug path has NO try/except:
        # the caller sees the venue error, not a silent {}.
        boom = RuntimeError("venue down")
        c, _ = self._client_returning(exc=boom)
        monkeypatch.setattr(p, "_get_unauth_client", lambda: c)

        with pytest.raises(RuntimeError) as excinfo:
            p.get_market_by_slug("s1")
        assert excinfo.value is boom


# ---------------------------------------------------------------------------
# get_market_book
# ---------------------------------------------------------------------------


class TestGetMarketBook:
    def test_success_returns_bbo_dict(self, monkeypatch):
        monkeypatch.setattr(
            p, "_get_unauth_client",
            lambda: _book_client(lambda slug: {"bbo": {"yes_bid": 0.5}}))

        assert p.get_market_book("s1") == {"bbo": {"yes_bid": 0.5}}

    def test_model_dump_result_is_converted(self, monkeypatch):
        class Modelish:
            def model_dump(self):
                return {"dumped": True}

        monkeypatch.setattr(
            p, "_get_unauth_client",
            lambda: _book_client(lambda slug: Modelish()))

        assert p.get_market_book("s2") == {"dumped": True}

    def test_non_dict_non_model_returns_empty_dict(self, monkeypatch):
        monkeypatch.setattr(
            p, "_get_unauth_client",
            lambda: _book_client(lambda slug: "not-a-book"))

        assert p.get_market_book("s3") == {}

    def test_404_returns_empty_dict_without_fallback(self, monkeypatch):
        def book_never_called(slug):
            raise AssertionError("no .book() fallback on 404")

        monkeypatch.setattr(
            p, "_get_unauth_client",
            lambda: _book_client(
                lambda slug: _exc(404, "not found"), book_never_called))

        assert p.get_market_book("s4") == {}

    def test_429_retry_then_success(self, monkeypatch):
        calls = {"n": 0}

        def bbo(slug):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _exc(429, "rate limited")
            return {"bbo": 2}

        monkeypatch.setattr(p, "_get_unauth_client", lambda: _book_client(bbo))

        assert p.get_market_book("s5") == {"bbo": 2}
        assert calls["n"] == 2

    def test_429_exhausted_returns_empty_without_fallback(self, monkeypatch):
        calls = {"n": 0}

        def bbo(slug):
            calls["n"] += 1
            raise _exc(429, "rate limited")

        def book_never_called(slug):
            raise AssertionError("no .book() fallback after 429 exhaustion")

        monkeypatch.setattr(
            p, "_get_unauth_client",
            lambda: _book_client(bbo, book_never_called))

        assert p.get_market_book("s6") == {}
        assert calls["n"] == 3  # _BOOK_429_ATTEMPTS

    def test_429_retry_after_zero_still_uses_floor_ladder(self, monkeypatch):
        # Retry-After: 0 must NOT collapse the ladder to a zero-second retry;
        # the published 1s/2s/4s floor still applies and it recovers.
        calls = {"n": 0}

        def bbo(slug):
            calls["n"] += 1
            if calls["n"] == 1:
                err = _exc(429, "slow down")
                err.response = types.SimpleNamespace(
                    headers={"retry-after": "0"})
                raise err
            return {"bbo": 3}

        monkeypatch.setattr(p, "_get_unauth_client", lambda: _book_client(bbo))

        assert p.get_market_book("s7") == {"bbo": 3}
        assert calls["n"] == 2

    def test_non_429_on_bbo_falls_back_to_book(self, monkeypatch):
        calls = {"bbo": 0, "book": 0}

        def bbo(slug):
            calls["bbo"] += 1
            raise _exc(500, "boom")

        def book(slug):
            calls["book"] += 1
            return {"book": "fallback"}

        monkeypatch.setattr(
            p, "_get_unauth_client", lambda: _book_client(bbo, book))

        assert p.get_market_book("s8") == {"book": "fallback"}
        assert calls == {"bbo": 1, "book": 1}

    def test_fallback_failure_returns_empty_dict(self, monkeypatch):
        def bbo(slug):
            raise _exc(500, "boom")

        def book(slug):
            raise _exc(503, "down")

        monkeypatch.setattr(
            p, "_get_unauth_client", lambda: _book_client(bbo, book))

        assert p.get_market_book("s9") == {}

    def test_guard_deny_skips_network_call(self, monkeypatch):
        class DenyGuard:
            def allow(self, path):
                return (False, "throttled")

            def record(self, *a, **k):
                pass

        monkeypatch.setattr(p, "_guard", lambda: DenyGuard())

        def must_not_be_called(slug):
            raise AssertionError("guard deny must not reach the network")

        monkeypatch.setattr(
            p, "_get_unauth_client", lambda: _book_client(must_not_be_called))

        assert p.get_market_book("s10") == {}

    def test_enforces_reads_rate_limit(self, monkeypatch):
        enforce = []
        monkeypatch.setattr(
            p, "_enforce_rate_limit",
            lambda *a, **k: enforce.append((a, k)))
        monkeypatch.setattr(
            p, "_get_unauth_client",
            lambda: _book_client(lambda slug: {"bbo": 1}))

        p.get_market_book("s11")

        assert enforce, "get_market_book must enforce the reads lane"
        assert any(k.get("lane") == "reads" for a, k in enforce)


# ---------------------------------------------------------------------------
# get_market_settlement
# ---------------------------------------------------------------------------


class TestGetMarketSettlement:
    def _client_returning(self, res=None, exc=None):
        rec = {"n": 0}

        class C:
            def __init__(self):
                self.markets = types.SimpleNamespace(
                    settlement=self._settlement)

            def _settlement(self, slug):
                rec["n"] += 1
                if exc is not None:
                    raise exc
                return res

        return C(), rec

    def test_dict_value_is_float_cast(self, monkeypatch):
        c, rec = self._client_returning(res={"settlement": 1})
        monkeypatch.setattr(p, "_get_client", lambda: c)

        res = p.get_market_settlement("m1")
        assert res == {"slug": "m1", "settlement": 1.0}
        assert isinstance(res["settlement"], float)
        assert rec["n"] == 1

    def test_object_attribute_is_read(self, monkeypatch):
        c, _ = self._client_returning(
            res=types.SimpleNamespace(settlement=0.0))
        monkeypatch.setattr(p, "_get_client", lambda: c)

        assert p.get_market_settlement("m2") == {
            "slug": "m2", "settlement": 0.0}

    def test_missing_settlement_key_returns_none(self, monkeypatch):
        c, _ = self._client_returning(res={"other": 1})
        monkeypatch.setattr(p, "_get_client", lambda: c)

        assert p.get_market_settlement("m3") is None

    def test_bare_exception_returns_none_and_never_raises(self, monkeypatch):
        # No "404"/"not found"/"not settled" text: still None, never raises.
        c, _ = self._client_returning(exc=RuntimeError("boom"))
        monkeypatch.setattr(p, "_get_client", lambda: c)

        assert p.get_market_settlement("m4") is None

    def test_uses_unauth_client_when_no_credentials(self, monkeypatch):
        c, _ = self._client_returning(res={"settlement": 1})
        monkeypatch.setattr(p, "_get_client", lambda: None)
        monkeypatch.setattr(p, "_get_unauth_client", lambda: c)

        assert p.get_market_settlement("m5") == {
            "slug": "m5", "settlement": 1.0}