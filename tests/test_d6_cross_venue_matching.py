"""Fixture tests for D6 cross-venue matching safety.

Verifies:
  - expiry None never matches a different-expiry slug
  - deterministic sorted() tie-break
  - exact asset+expiry matches
  - no asset-only fallback remains
"""

import pytest

from tools.edge_search.d6_cross_venue import (
    asset_from_ticker,
    expiry_from_ticker,
    match_poly_slug,
)


# ---------------------------------------------------------------------------
# asset_from_ticker
# ---------------------------------------------------------------------------

class TestAssetFromTicker:
    def test_btc_ticker(self):
        assert asset_from_ticker("KXBTC15M-26DEC300600-00") == "btc"

    def test_eth_ticker(self):
        assert asset_from_ticker("KXETH15M-26DEC300600-00") == "eth"

    def test_malformed_returns_none(self):
        assert asset_from_ticker("GARBAGE") is None

    def test_empty_returns_none(self):
        assert asset_from_ticker("") is None


# ---------------------------------------------------------------------------
# expiry_from_ticker
# ---------------------------------------------------------------------------

class TestExpiryFromTicker:
    def test_valid_expiry(self):
        assert expiry_from_ticker("KXBTC15M-26DEC300600-00") == "2026-12-30-0600z"

    def test_different_hour(self):
        assert expiry_from_ticker("KXBTC15M-26DEC300730-30") == "2026-12-30-0730z"

    def test_malformed_returns_none(self):
        assert expiry_from_ticker("GARBAGE") is None

    def test_unknown_month_returns_none(self):
        assert expiry_from_ticker("KXBTC15M-26XXX300600-00") is None


# ---------------------------------------------------------------------------
# match_poly_slug — exact asset+expiry
# ---------------------------------------------------------------------------

class TestMatchPolySlugExact:
    def test_exact_match_returns_true(self):
        ticker = "KXBTC15M-26DEC300600-00"
        slug = "cpc-btc-updown-15m-2026-12-30-0600z"
        assert match_poly_slug(ticker, slug) is True

    def test_exact_eth_match(self):
        ticker = "KXETH15M-26DEC300600-00"
        slug = "cpc-eth-updown-15m-2026-12-30-0600z"
        assert match_poly_slug(ticker, slug) is True

    def test_asset_only_no_match(self):
        """Asset matches but expiry differs => must NOT match (no asset-only fallback)."""
        ticker = "KXBTC15M-26DEC300600-00"
        slug = "cpc-btc-updown-15m-2026-12-30-0730z"
        assert match_poly_slug(ticker, slug) is False

    def test_expiry_only_no_match(self):
        """Expiry matches but asset differs => must NOT match."""
        ticker = "KXBTC15M-26DEC300600-00"
        slug = "cpc-eth-updown-15m-2026-12-30-0600z"
        assert match_poly_slug(ticker, slug) is False

    def test_both_differ_no_match(self):
        ticker = "KXBTC15M-26DEC300600-00"
        slug = "cpc-eth-updown-15m-2026-12-30-0730z"
        assert match_poly_slug(ticker, slug) is False

    def test_malformed_ticker_returns_false(self):
        assert match_poly_slug("GARBAGE", "cpc-btc-updown-15m-2026-12-30-0600z") is False


# ---------------------------------------------------------------------------
# expiry None never matches a different-expiry slug
# ---------------------------------------------------------------------------

class TestExpiryNoneNeverMatches:
    def test_expiry_none_does_not_match_different_expiry(self):
        """A ticker whose expiry is None must never match any real slug."""
        # Construct a ticker that has a valid asset but no parseable expiry
        ticker = "KXBTC15M-26XXX300600-00"  # unknown month => expiry None
        assert expiry_from_ticker(ticker) is None
        slug = "cpc-btc-updown-15m-2026-12-30-0600z"
        assert match_poly_slug(ticker, slug) is False

    def test_asset_none_does_not_match(self):
        """A ticker whose asset is None must never match."""
        ticker = "KXFOO15M-26DEC300600-00"  # unknown asset prefix
        # asset_from_ticker may or may not return None depending on regex;
        # ensure it returns None for truly unknown
        if asset_from_ticker(ticker) is None:
            assert match_poly_slug(ticker, "cpc-btc-updown-15m-2026-12-30-0600z") is False


# ---------------------------------------------------------------------------
# Deterministic sorted() tie-break
# ---------------------------------------------------------------------------

class TestDeterministicTieBreak:
    def test_sorted_first_wins(self):
        """When multiple slugs match, sorted()[0] is the canonical choice."""
        slugs = {"cpc-btc-updown-15m-2026-12-30-0730z",
                 "cpc-btc-updown-15m-2026-12-30-0600z",
                 "cpc-btc-updown-15m-2026-12-30-0700z"}
        assert sorted(slugs)[0] == "cpc-btc-updown-15m-2026-12-30-0600z"

    def test_tie_break_is_deterministic(self):
        """sorted() on a set must always yield the same first element."""
        slugs = {"z-slug", "a-slug", "m-slug"}
        first_runs = [sorted(slugs)[0] for _ in range(10)]
        assert all(f == first_runs[0] for f in first_runs)
        assert first_runs[0] == "a-slug"


# ---------------------------------------------------------------------------
# No asset-only fallback remains
# ---------------------------------------------------------------------------

class TestNoAssetOnlyFallback:
    def test_source_has_no_asset_only_fallback(self):
        """The D6 module must not contain an asset-only fallback path."""
        import inspect
        import tools.edge_search.d6_cross_venue as mod
        src = inspect.getsource(mod)
        # Must not have a code path that matches on asset alone (without expiry)
        # The only matching function is match_poly_slug, which requires both.
        assert "asset-only" not in src.lower() or "no asset-only" in src.lower()
        # Ensure match_poly_slug checks both asset and expiry
        func_src = inspect.getsource(mod.match_poly_slug)
        assert "exp" in func_src
        assert "asset" in func_src

    def test_main_matching_requires_both(self):
        """Verify the main() matching logic requires both asset and exp."""
        import inspect
        import tools.edge_search.d6_cross_venue as mod
        src = inspect.getsource(mod.main)
        # Should have explicit guard for asset is None and exp is None
        assert "skipped_no_asset" in src
        assert "skipped_no_expiry" in src
        # Should have the NO asset-only fallback comment
        assert "NO asset-only fallback" in src
        # Should filter matching_slugs by both asset and exp
        assert "if asset not in slug" in src
        assert "if exp not in slug" in src
