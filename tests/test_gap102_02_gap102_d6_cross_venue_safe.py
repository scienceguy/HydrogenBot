#!/usr/bin/env python3
"""GAP102-02 extended audit: tools/edge_search/d6_cross_venue_safe.py, expiry_from_slug.

GAP102-02 focus: expiry_from_slug - the one public symbol no existing test
exercises (tests/test_d6_cross_venue_matching.py and
tests/test_d6_cross_venue_safe.py cover expiry_from_ticker/asset_from_ticker/
select_best_poly_slug only). This file extends the module with:

  expiry_from_slug
    - ISO digit form ...-YYYY-MM-DD-HHMM -> canonical token (lowercase ok,
      embedded in a longer slug, trailing 'z' ignored)
    - compact form YY MON DD HHMM, the repo's LIVE Poly slug convention
      (cpc-btc-updown-15m-26NOV201530, used by crossvenue.py) ->
      2026-11-20-1530z   [PINNED GAP: the compact branch swaps yy and dd and
      returns 2020-11-26-1530z, so no compact slug can ever match a Kalshi
      ticker; expiry_from_ticker and crossvenue.parse_kalshi_event both use
      the correct YY MON DD HHMM order]
    - invalid month compact -> None; empty/whitespace/no token -> None
    - impossible calendar dates accepted (26FEB310600, 26DEC000000,
      26DEC302400, 2026-13-45-9999) -> non-real tokens
      [PINNED GAP: the strict matcher can match impossible dates]
    - ISO form with a T and colon (2026-12-30T06:00) -> None although
      expiry_from_ticker accepts the same token   [PINNED GAP: asymmetric,
      a missed match]
    - None input raises AttributeError instead of returning None
      [PINNED GAP: malformed non-str input is not guarded]
  select_best_poly_slug
    - compact slug end-to-end vs its Kalshi ticker [PINNED GAP: skipped_no_poly]
    - ISO slug still matches (positive control)
    - asset-only never matches; wrong asset skipped; duplicate-length tie-break
      is shortest-then-lexical

DRY-only: pure string logic, no network/keys/services, no production edits.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tools" / "edge_search"))

from d6_cross_venue_safe import (  # noqa: E402
    asset_from_ticker,
    expiry_from_slug,
    expiry_from_ticker,
    select_best_poly_slug,
)

TOKEN_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(\d{4})z$")


def _is_real_token(token: object) -> bool:
    """True only for a canonical token whose date/time actually exists."""
    if not isinstance(token, str):
        return False
    m = TOKEN_RE.match(token)
    if not m:
        return False
    y, mo, d, hhmm = (int(g) for g in m.groups())
    try:
        dt.datetime(y, mo, d)
    except ValueError:
        return False
    return 0 <= hhmm <= 2359


# ---------------------------------------------------------------------------
# expiry_from_slug - ISO digit form (the correct path)
# ---------------------------------------------------------------------------


class TestExpiryFromSlugISO:
    def test_iso_digit_form_canonical(self):
        assert expiry_from_slug("cpc-btc-updown-15m-2026-12-30-0600z") == (
            "2026-12-30-0600z")

    def test_iso_lowercase_accepted(self):
        assert expiry_from_slug("btc-updown-15m-2026-12-30-0600") == (
            "2026-12-30-0600z")

    def test_iso_embedded_in_longer_slug(self):
        assert expiry_from_slug(
            "some-prefix-btc-updown-15m-2026-12-30-0600z-suffix") == (
            "2026-12-30-0600z")


# ---------------------------------------------------------------------------
# expiry_from_slug - compact form (the live Poly slug convention)
# ---------------------------------------------------------------------------


class TestExpiryFromSlugCompact:
    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): expiry_from_slug's compact branch assigns the first "
        "two digits to 'dd' and digits 5-7 to 'yy', so the live Poly slug "
        "convention cpc-btc-updown-15m-26NOV201530 (YY MON DD HHMM) parses "
        "to 2020-11-26-1530z instead of 2026-11-20-1530z, while "
        "expiry_from_ticker and crossvenue.parse_kalshi_event use the correct "
        "order. If this XPASSes the swap is fixed and the assertion becomes "
        "the contract."))
    def test_compact_live_slug_matches_kalshi_ticker_token(self):
        ticker = "KXBTC15M-26NOV201530-00"
        slug = "cpc-btc-updown-15m-26NOV201530"
        kalshi_token = expiry_from_ticker(ticker)
        assert expiry_from_slug(slug) == kalshi_token == "2026-11-20-1530z"

    def test_compact_invalid_month_returns_none(self):
        assert expiry_from_slug("cpc-btc-updown-15m-26XXX201530") is None

    def test_compact_two_digit_year_is_padded_to_2000s(self):
        # 26 must become 2026, not 1926 or 26; the exact token is pinned by
        # the xfail test above (which also catches the yy/dd swap).
        got = expiry_from_slug("26NOV201530")
        assert got is not None and got.startswith("20")


# ---------------------------------------------------------------------------
# expiry_from_slug - malformed / empty input
# ---------------------------------------------------------------------------


class TestExpiryFromSlugMalformed:
    @pytest.mark.parametrize("slug", ["", "   ", "no date here", "-----", "BTC"])
    def test_no_token_returns_none(self, slug):
        assert expiry_from_slug(slug) is None

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): expiry_from_slug(None) raises AttributeError "
        "('NoneType' object has no attribute 'upper') instead of returning "
        "None, so malformed non-str input crashes the caller instead of being "
        "skipped like an empty slug. If this XPASSes the guard is added and "
        "the assertion becomes the contract."))
    def test_none_input_returns_none(self):
        assert expiry_from_slug(None) is None

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): expiry_from_slug does not accept the ISO T form "
        "'2026-12-30T06:00' that expiry_from_ticker accepts and returns for "
        "the same instant, so a slug carrying that form silently fails to "
        "match. If this XPASSes the ISO T form is accepted and the assertion "
        "becomes the contract."))
    def test_iso_t_form_is_accepted_like_expiry_from_ticker(self):
        assert expiry_from_slug("btc-updown-15m-2026-12-30T06:00z") == (
            "2026-12-30-0600z")


# ---------------------------------------------------------------------------
# expiry_from_slug - impossible calendar dates (the strict-matcher gap)
# ---------------------------------------------------------------------------


class TestExpiryFromSlugImpossibleDates:
    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): expiry_from_slug does not validate the calendar, so "
        "impossible dates are returned as canonical tokens (26FEB310600 -> "
        "2026-02-31-0600z, 26DEC000000 -> 2026-12-00-0000z, "
        "26DEC302400 -> 2026-12-30-2400z, 2026-13-45-9999 -> "
        "2026-13-45-9999z). A strict cross-venue matcher must not produce a "
        "token that cannot exist. If this XPASSes the validation is added "
        "and the assertion becomes the contract."))
    def test_impossible_dates_are_rejected_not_returned(self):
        bad = [
            "26FEB310600",      # Feb 31 does not exist
            "26DEC000000",      # day 00
            "26DEC302400",      # hour 24
            "2026-13-45-9999",  # month 13, day 45, minute 99
            "2026-02-30-0600",  # Feb 30
        ]
        for slug in bad:
            token = expiry_from_slug(slug)
            assert _is_real_token(token), (
                f"{slug!r} produced {token!r}, which is not a real calendar "
                "token; expected None or a real token")


# ---------------------------------------------------------------------------
# select_best_poly_slug - end-to-end with the compact slug convention
# ---------------------------------------------------------------------------


class TestSelectBestPolySlug:
    def test_iso_slug_matches_ticker_positive_control(self):
        matched, reason = select_best_poly_slug(
            "KXBTC15M-26DEC300600-00",
            ["cpc-btc-updown-15m-2026-12-30-0600z"],
        )
        assert matched == "cpc-btc-updown-15m-2026-12-30-0600z"
        assert reason == "matched"

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): end to end, a compact Poly slug "
        "'cpc-btc-updown-15m-26NOV201530' never matches its Kalshi ticker "
        "'KXBTC15M-26NOV201530-00' - select_best_poly_slug returns "
        "(None, 'skipped_no_poly') - because expiry_from_slug swaps yy/dd. "
        "This is a missed trade (strict matcher refuses asset-only), not a "
        "false match. If this XPASSes the swap is fixed and the assertion "
        "becomes the contract."))
    def test_compact_slug_matches_its_ticker_end_to_end(self):
        matched, reason = select_best_poly_slug(
            "KXBTC15M-26NOV201530-00",
            ["cpc-btc-updown-15m-26NOV201530"],
        )
        assert matched == "cpc-btc-updown-15m-26NOV201530"
        assert reason == "matched"

    def test_asset_only_never_matches(self):
        # Valid asset, no expiry token at all -> must refuse, never fall back
        # to asset-only matching.
        matched, reason = select_best_poly_slug(
            "KXBTC15M-UNKNOWN-00",
            ["cpc-btc-updown-15m-2026-12-30-0600z"],
        )
        assert matched is None
        assert reason == "skipped_no_expiry"

    def test_wrong_asset_skipped(self):
        matched, reason = select_best_poly_slug(
            "KXETH15M-26DEC300600-00",
            ["cpc-btc-updown-15m-2026-12-30-0600z"],
        )
        assert matched is None
        assert reason == "skipped_no_poly"

    def test_tie_break_shortest_then_lexical(self):
        slugs = [
            "cpc-btc-updown-15m-2026-12-30-0600z-long",
            "cpc-btc-updown-15m-2026-12-30-0600z",
        ]
        matched, reason = select_best_poly_slug(
            "KXBTC15M-26DEC300600-00", slugs)
        assert matched == "cpc-btc-updown-15m-2026-12-30-0600z"
        assert reason == "matched"

    def test_asset_from_ticker_helper_still_works(self):
        assert asset_from_ticker("KXBTC15M-26NOV201530-00") == "btc"
        assert asset_from_ticker("GARBAGE") is None