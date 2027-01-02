#!/usr/bin/env python3
"""GAP111-08: DRY-only edge audit of tools/edge_search/d6_cross_venue_safe.py.

EXISTING COVERAGE (not duplicated here):
  tests/test_d6_cross_venue_safe.py: exact match wins; shortest-then-lexical
    tie-break; no asset / unknown expiry / wrong asset reasons; basic parsers
    (KXBTC15M compact, KXETHD, ISO T ticker, GARBAGE -> None).
  tests/test_gap102_02 (extended audit): expiry_from_slug ISO digit form,
    lowercase and embedded; compact live slug end-to-end [xfail: yy/dd swap];
    invalid month compact; no-token inputs incl. ""/"   "/"no date here"/
    "-----"/"BTC"; None raises AttributeError [xfail]; ISO T slug form [xfail];
    impossible dates [xfail]; select_best ISO positive control, compact
    end-to-end [xfail], asset-only never matches, wrong asset skipped,
    tie-break shortest-then-lexical, asset_from_ticker helper (KXBTC15M/GARBAGE).

GAPS THIS FILE FILLS (the edges those suites leave open):
  1. asset_from_ticker EP: empty string / whitespace-only -> None (existing only
     tests a non-empty "GARBAGE").
  2. asset_from_ticker full asset map: KXETH15M/KXETHD -> eth, KXSOL -> sol,
     KXXRP -> xrp, KXBTCD -> btc (the shorter KXBTC/KXETH prefixes are shadowed
     by the longer 15M/D forms, but every map entry is exercised).
  3. asset_from_ticker huge input: a 5k-char prefix with the token near the end
     still maps (no anchoring/length assumption).
  4. asset_from_ticker non-str input (None) -> AttributeError instead of None
     [xfail tripwire; GAP102 pinned the sibling expiry_from_slug(None) but not
     this entry point].
  5. expiry_from_ticker EP: "" / whitespace / "KXBTC15M" (asset-only, no token)
     / "KXBTC15M-UNKNOWN-00" -> None.
  6. expiry_from_ticker compact invalid month ("26FOO201530") -> None (GAP102
     pinned the invalid-month case for expiry_from_slug only).
  7. expiry_from_ticker format boundary: ISO with a space ("2026-12-30 06:00")
     -> None; only the T form is accepted (strict is correct here, documented).
  8. expiry_from_ticker ISO T form is NOT canonicalized: it returns
     "2026-12-30T06:00-0600z" instead of "2026-12-30-0600z" [xfail tripwire:
     the matcher then never matches a canonical slug].
  9. end to end: an ISO-form ticker never matches a canonical ISO-dash slug
     [xfail tripwire: same root as 8, user-facing missed match].
 10. expiry_from_ticker accepts an off-by-one extra digit in the compact time
     ("26NOV2015300" parsed as 1530) because the regex is not boundary-anchored
     [xfail tripwire: a malformed 7-digit time should not yield a token].
 11. select_best_poly_slug EP: empty candidate iterable ([] / ()) ->
     (None, "skipped_no_poly").
 12. select_best_poly_slug reason precedence: asset check before expiry check
     before candidate iteration (no-asset/no-expiry tickers against empty
     candidate sets; existing tests always pass a non-empty candidate list).
 13. select_best_poly_slug ordering: the same candidate set as list / reversed
     list / set / generator yields the identical matched slug and reason,
     including a length-based winner that is not first in the list.
 14. select_best_poly_slug huge/junk candidates: a 10k-char invalid slug, "" and
     single-char entries do not block a valid small slug from matching.
 15. select_best_poly_slug non-string slug entry (None among valid slugs) raises
     AttributeError instead of being skipped [xfail tripwire; the docstring says
     rows without a valid asset or expiry are skipped, but a non-str slug
     crashes the loop].

PINNED OBSERVATION (docstring only, no assertion): expiry_from_ticker's ISO branch
is the only producer of a non-canonical token; every other path emits
YYYY-MM-DD-HHMMz. Non-finite/negative inputs are not applicable: these are pure
string functions with no numeric parameters, so that part of the generic edge
list is explicit rather than implied.

Scope: production read-only (module imported, never edited). Pure/mocked fixtures
(no network/keys/services; the module makes no calls), DRY only, ASCII only.
"""
from __future__ import annotations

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

TICKER_BTC = "KXBTC15M-26DEC300600-00"
SLUG_BTC = "cpc-btc-updown-15m-2026-12-30-0600z"
SLUGS = [SLUG_BTC, "cpc-eth-updown-15m-2026-12-30-0600z",
         "cpc-btc-updown-15m-2026-12-30-0715z"]


# --- 1-4: asset_from_ticker EP, map, huge, non-str ---------------------------


@pytest.mark.parametrize("ticker", ["", "   ", "\t\n", "\n"])
def test_asset_from_ticker_empty_and_whitespace_returns_none(ticker):
    """EP: empty/whitespace-only ticker has no asset (existing only uses GARBAGE)."""
    assert asset_from_ticker(ticker) is None


@pytest.mark.parametrize("ticker,asset", [
    ("KXETH15M-26DEC300600-00", "eth"),
    ("KXETHD-26DEC300600-00", "eth"),
    ("KXSOL-26DEC300600-00", "sol"),
    ("KXXRP-26DEC300600-00", "xrp"),
    ("KXBTCD-26DEC300600-00", "btc"),
])
def test_asset_from_ticker_full_asset_map(ticker, asset):
    """Every ASSET_MAP entry maps, including the 15M/D shadowed prefixes."""
    assert asset_from_ticker(ticker) == asset


def test_asset_from_ticker_huge_input_maps():
    """Huge input with the token near the end still maps (no length assumption)."""
    ticker = "X" * 5000 + TICKER_BTC
    assert asset_from_ticker(ticker) == "btc"
    assert expiry_from_ticker(ticker) == "2026-12-30-0600z"


@pytest.mark.xfail(strict=False, reason=(
    "GAP (module-side, pinned not fixed; production fix belongs to the "
    "orchestrator): asset_from_ticker(None) raises AttributeError ('NoneType' "
    "object has no attribute 'upper') instead of returning None, so malformed "
    "non-str input crashes the caller. GAP102 pinned the sibling "
    "expiry_from_slug(None) but not this entry point. If this XPASSes the "
    "guard is added and the assertion becomes the contract."))
def test_asset_from_ticker_non_string_returns_none():
    assert asset_from_ticker(None) is None


# --- 5-10: expiry_from_ticker EP, invalid month, format, ISO canonicalization,
# --- off-by-one --------------------------------------------------------------


@pytest.mark.parametrize("ticker", ["", "   ", "KXBTC15M", "KXBTC15M-UNKNOWN-00"])
def test_expiry_from_ticker_empty_whitespace_and_asset_only_return_none(ticker):
    """EP: no expiry token -> None, including asset-only and UNKNOWN tickers."""
    assert expiry_from_ticker(ticker) is None


def test_expiry_from_ticker_compact_invalid_month_returns_none():
    """EP: compact token with a non-month abbreviation yields no token."""
    assert expiry_from_ticker("KXBTC15M-26FOO201530-00") is None


def test_expiry_from_ticker_iso_space_separator_returns_none():
    """Format boundary: only the T form is accepted; a space is not a token."""
    assert expiry_from_ticker("KXBTC15M-2026-12-30 06:00-00") is None


@pytest.mark.xfail(strict=False, reason=(
    "GAP (module-side, pinned not fixed; production fix belongs to the "
    "orchestrator): the ISO branch of expiry_from_ticker does not canonicalize. "
    "It splits the token on '-' and keeps the T/colon attached to the day "
    "segment, returning '2026-12-30T06:00-0600z' instead of the canonical "
    "'2026-12-30-0600z'. That non-canonical token can never equal "
    "expiry_from_slug's output, so an ISO-form ticker matches no slug. If this "
    "XPASSes the branch canonicalizes and the assertion becomes the contract."))
def test_expiry_from_ticker_iso_t_form_is_canonical():
    assert expiry_from_ticker("KXBTC15M-2026-12-30T06:00-00") == (
        "2026-12-30-0600z")


@pytest.mark.xfail(strict=False, reason=(
    "GAP (module-side, pinned not fixed; production fix belongs to the "
    "orchestrator): end to end, the non-canonical ISO token from "
    "expiry_from_ticker('KXBTC15M-2026-12-30T06:00-00') never equals the "
    "canonical slug token, so select_best_poly_slug returns "
    "(None, 'skipped_no_poly') - a missed match. Same root as the xfail above. "
    "If this XPASSes the ticker canonicalizes and the assertion becomes the "
    "contract."))
def test_select_best_iso_ticker_never_matches_canonical_slug():
    matched, reason = select_best_poly_slug(
        "KXBTC15M-2026-12-30T06:00-00", [SLUG_BTC])
    assert matched == SLUG_BTC
    assert reason == "matched"


@pytest.mark.xfail(strict=False, reason=(
    "GAP (module-side, pinned not fixed; production fix belongs to the "
    "orchestrator): the compact regex is not boundary-anchored, so an extra "
    "time digit is silently absorbed: '26NOV2015300' parses as 1530 and yields "
    "'2026-11-20-1530z' instead of rejecting the malformed 7-digit time. If "
    "this XPASSes the regex requires the full token and the assertion becomes "
    "the contract."))
def test_expiry_from_ticker_compact_extra_digit_absorbed():
    assert expiry_from_ticker("KXBTC15M-26NOV2015300-00") is None


# --- 11-15: select_best_poly_slug EP, precedence, order, junk, non-str ------


@pytest.mark.parametrize("candidates", [[], ()])
def test_select_best_empty_candidate_iterable_returns_skipped_no_poly(candidates):
    """EP: no candidates -> skipped_no_poly, not an exception."""
    matched, reason = select_best_poly_slug(TICKER_BTC, candidates)
    assert matched is None
    assert reason == "skipped_no_poly"


def test_select_best_reason_precedence_asset_then_expiry_then_candidates():
    """Precedence: no asset beats no expiry; no expiry beats empty candidates."""
    assert select_best_poly_slug("GARBAGE", SLUGS) == (None, "skipped_no_asset")
    assert select_best_poly_slug("KXBTC15M-UNKNOWN", []) == (
        None, "skipped_no_expiry")


def test_select_best_order_independent_across_containers_and_generator():
    """Ordering: list/reversed/set/generator give the same winner (shortest)."""
    slugs = [
        "cpc-btc-updown-15m-2026-12-30-0600z-long",
        SLUG_BTC,
        "cpc-eth-updown-15m-2026-12-30-0600z",
        "cpc-btc-updown-15m-2026-12-30-0715z",
    ]
    expected = (SLUG_BTC, "matched")
    for candidates in (slugs, list(reversed(slugs)), set(slugs),
                      (s for s in slugs)):
        assert select_best_poly_slug(TICKER_BTC, candidates) == expected


def test_select_best_huge_and_junk_candidates_still_match_valid():
    """Huge invalid slug, "" and single-char entries must not block the match."""
    huge_invalid = "x" * 10000 + "btc-updown-15m-2026-12-31-0600z"
    matched, reason = select_best_poly_slug(
        TICKER_BTC, [huge_invalid, "", "x", SLUG_BTC])
    assert matched == SLUG_BTC
    assert reason == "matched"


@pytest.mark.xfail(strict=False, reason=(
    "GAP (module-side, pinned not fixed; production fix belongs to the "
    "orchestrator): select_best_poly_slug does not skip non-string slug entries "
    "- a None among valid slugs raises AttributeError on slug.lower() instead "
    "of being skipped like an entry with no asset/expiry. The module docstring "
    "promises rows without a valid asset or expiry are skipped. If this XPASSes "
    "the entry is skipped and the assertion becomes the contract."))
def test_select_best_non_string_slug_entry_is_skipped():
    matched, reason = select_best_poly_slug(
        TICKER_BTC, [None, SLUG_BTC])
    assert matched == SLUG_BTC
    assert reason == "matched"