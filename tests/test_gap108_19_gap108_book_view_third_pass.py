"""GAP108-19 third-pass edge audit: book_view.py seams the primary suites leave open.

Existing coverage mapped first by grepping the book_view test files:
tests/test_gap46_03_gap46_book_view_crossed_book.py and
tests/test_gap64_19_gap64_book_view.py.

Checked and already pinned - NOT duplicated here:
- get_book_view() singleton contract and default empty queries (gap64_19).
- _convert_kalshi_book sorting, missing sections -> empty, bad level -> None
  (gap46_03).
- _convert_poly_book NO complement (1 - YES) and bad level -> None (gap46_03).
- consolidate string-strike match / None when no venue / best across venues /
  empty book -> None bests / query helper delegation / update_kalshi_orderbook
  stores / delta before snapshot is a noop (gap46_03).
- YES-side delta upsert/update/remove/sort and delta-before-snapshot noop
  (gap46_03).
- Characterization that book_view does not reject crossed / one-sided /
  zero-negative books at parse time, and the int-strike TypeError defect
  (gap46_03) - both pinned there, not re-argued here.

Filled gaps in this file:
1. NO-side delta (no_changes) upsert/update/remove/sort - the YES path was
   tested but the NO path was never exercised.
2. YES ask-side upsert/update/insert-sort (the existing delta test only had a
   bid upsert and an ask removal).
3. Delta changes with missing price/size are skipped without affecting valid
   changes (error-guessing; _apply_kalshi_delta's `continue` path).
4. None snapshots -> None from both converters (the AttributeError catch), not
   a crash (null input).
5. Poly zero/negative/out-of-range prices are NOT range-checked (the same
   unpinned gap class as the kalshi zero-negative characterization in gap46_03;
   the poly path was never pinned).
6. consolidate with a non-integer string strike ("100.5") raises ValueError in
   str(int(strike)) - the same defect class as the pinned int-strike TypeError,
   error path pinned here.
7. Loose matching: a strike that is a substring but not a suffix ("00" vs
   "-100") still matches, and an empty strike matches any ticker - documented
   matching-policy observations, not changed (test-only lane).
8. venue_prices on a one-sided venue yields None for the missing side and
   cross_venue_spread returns None when no both-side pair exists (partial book,
   no IndexError).
9. best_* tie-break is the first inserted venue, not the larger size (EP).

Strict-xfail production gap (not pinned anywhere):
G1 _convert_poly_book does not sort YES levels, and best_* trusts index 0, so
   an unsorted poly snapshot yields the wrong best bid/ask on both sides (and
   the derived NO levels inherit the same order). The kalshi converter sorts;
   the poly converter does not.

Pure/mocked fixtures: no network, no keys, no live services. DRY only.
ASCII only. No production edits.
"""
from __future__ import annotations

import pytest

import book_view as bv


def _ob(yes_bids=None, yes_asks=None, no_bids=None, no_asks=None):
    """Build a Kalshi-style orderbook dict."""
    return {
        "yes_bids": yes_bids if yes_bids is not None else [],
        "yes_asks": yes_asks if yes_asks is not None else [],
        "no_bids": no_bids if no_bids is not None else [],
        "no_asks": no_asks if no_asks is not None else [],
    }


# ---------- NO-side delta and ask-side delta (untested paths) ----------

def test_delta_no_changes_upserts_updates_removes_and_sorts():
    """no_changes takes the same upsert/remove/sort path as yes_changes."""
    snapshot = _ob(no_bids=[{"price": 40, "size": 1}],
                   no_asks=[{"price": 60, "size": 1}])
    bv_ = bv.BookView()
    bv_._apply_kalshi_delta(snapshot, {
        "no_changes": [
            {"price": 45, "size": 2, "side": "bid"},   # insert
            {"price": 45, "size": 9, "side": "bid"},   # update to 9
            {"price": 55, "size": 1, "side": "ask"},   # insert between
            {"price": 40, "size": 0, "side": "bid"},   # remove
        ],
    })
    assert [l["price"] for l in snapshot["no_bids"]] == [45]
    assert snapshot["no_bids"][0]["size"] == 9
    assert [l["price"] for l in snapshot["no_asks"]] == [55, 60]


def test_delta_yes_changes_ask_side_upserts_updates_and_sorts():
    """The existing delta test only had a bid upsert and an ask removal."""
    snapshot = _ob(yes_asks=[{"price": 60, "size": 1},
                          {"price": 70, "size": 1}])
    bv_ = bv.BookView()
    bv_._apply_kalshi_delta(snapshot, {"yes_changes": [
        {"price": 65, "size": 3, "side": "ask"},   # insert between 60 and 70
        {"price": 60, "size": 4, "side": "ask"},   # update 60 to 4
    ]})
    assert [l["price"] for l in snapshot["yes_asks"]] == [60, 65, 70]
    assert snapshot["yes_asks"][0]["size"] == 4


def test_delta_skips_changes_with_missing_price_or_size():
    """Malformed changes are skipped; valid changes in the same batch still apply."""
    snapshot = _ob(yes_bids=[{"price": 50, "size": 1}])
    bv_ = bv.BookView()
    bv_._apply_kalshi_delta(snapshot, {"yes_changes": [
        {"size": 1, "side": "bid"},                # missing price -> skip
        {"price": 60, "side": "bid"},              # missing size -> skip
        {"price": None, "size": 1, "side": "bid"},  # price None -> skip
        {"price": 70, "size": 0, "side": "bid"},   # remove absent level -> no-op
        {"price": 80, "size": 2, "side": "bid"},   # valid
    ]})
    # bids are sorted descending: 80 first, and the skipped 60/70 never landed
    assert [l["price"] for l in snapshot["yes_bids"]] == [80, 50]


# ---------- null / malformed converter inputs ----------

def test_convert_none_snapshots_return_none():
    """A None snapshot is caught by the converters' broad except -> None."""
    assert bv.BookView()._convert_kalshi_book("T", None) is None
    assert bv.BookView()._convert_poly_book("s", None) is None


def test_convert_poly_zero_negative_out_of_range_not_range_checked():
    """Characterization: the poly path has no range validation.

    Same unpinned gap class as the kalshi zero-negative test in gap46_03; the
    poly path was never pinned. Values pass through and the NO complement is
    1 - price, including out-of-range complements.
    """
    ob = {
        "yes_bids": [{"price": 0, "size": 1}, {"price": -5, "size": 2}],
        "yes_asks": [{"price": 150, "size": 3}],
    }
    vb = bv.BookView()._convert_poly_book("s", ob)
    assert vb is not None
    assert [l.price for l in vb.yes_bids] == [0, -5]  # not clamped, not sorted
    assert [l.price for l in vb.no_asks] == [1.0, 6.0]  # 1 - 0, 1 - (-5)
    assert [l.price for l in vb.no_bids] == [-149.0]     # 1 - 150


# ---------- consolidate matching / error paths ----------

def test_consolidate_non_integer_string_strike_raises_valueerror():
    """Error path: '100.5' is not a substring, so str(int('100.5')) raises.

    Same defect class as the pinned int-strike TypeError in gap46_03; pinned
    here so the string-strike error path is visible too.
    """
    bv_ = bv.BookView()
    bv_.update_kalshi_orderbook("KXBTC15M-100", _ob(yes_bids=[{"price": 90, "size": 1}]))
    with pytest.raises(ValueError):
        bv_.consolidate("M", "100.5")


def test_consolidate_substring_not_suffix_matches():
    """Matching is loose: '00' is a substring of '-100', so it matches.

    Documents the matching policy (substring before suffix); not changed here
    (test-only lane; any matching-policy fix is a production decision).
    """
    bv_ = bv.BookView()
    bv_.update_kalshi_orderbook("KXBTC15M-100", _ob(yes_bids=[{"price": 90, "size": 1}]))
    book = bv_.consolidate("M", "00")
    assert book is not None
    assert book.strike == "00"
    assert set(book.venue_books) == {"kalshi"}


def test_consolidate_empty_strike_matches_any_ticker():
    """Malformed input: '' is a substring of every ticker and matches the first.

    Pinned as observed behavior; not changed (test-only lane).
    """
    bv_ = bv.BookView()
    bv_.update_kalshi_orderbook("KXBTC15M-100", _ob(yes_bids=[{"price": 90, "size": 1}]))
    book = bv_.consolidate("M", "")
    assert book is not None
    assert book.strike == ""


# ---------- partial books and tie-breaking ----------

def test_venue_prices_one_sided_venue_none_and_spread_none_when_unpaired():
    """A one-sided venue gives None for the missing side; no both-side pair ->
    cross_venue_spread is None rather than a crash or a half-spread."""
    bv_ = bv.BookView()
    bv_.update_kalshi_orderbook("ONE-100", _ob(yes_bids=[{"price": 90, "size": 1}]))
    book = bv_.consolidate("ONE-100", "100")
    assert book is not None
    vp = bv_.venue_prices("ONE-100")
    assert vp["kalshi"]["yes_bid"] == 90
    assert vp["kalshi"]["yes_ask"] is None
    assert bv_.cross_venue_spread("ONE-100") is None


def test_best_tie_break_returns_first_inserted_venue():
    """Equal top bid: the first inserted venue wins, not the larger size."""
    kalshi_vb = bv.VenueBook(
        venue="kalshi", market_id="A",
        yes_bids=[bv.Level(90, 1)], yes_asks=[bv.Level(95, 1)],
    )
    poly_vb = bv.VenueBook(
        venue="polymarket_us", market_id="B",
        yes_bids=[bv.Level(90, 5)], yes_asks=[bv.Level(96, 1)],
    )
    book = bv.ConsolidatedBook(
        market_id="M", strike="100",
        venue_books={"kalshi": kalshi_vb, "polymarket_us": poly_vb},
    )
    best = book.best_yes_bid()
    assert best.price == 90
    assert best.size == 1  # first inserted wins the tie


# ---------- strict xfail: production gap ----------

@pytest.mark.xfail(
    strict=True,
    reason=("G1: _convert_poly_book does not sort YES levels and best_* trusts "
            "index 0, so an unsorted poly snapshot yields the wrong best on "
            "both sides; the kalshi converter sorts, the poly converter does not"))
def test_poly_unsorted_levels_produce_wrong_best():
    """An unsorted poly snapshot must still yield the true best bid/ask.

    Currently fails: yes_bids[0]=0.40 instead of the max 0.60, and the same
    off-by-one for asks and the derived NO levels.
    """
    bv_ = bv.BookView()
    bv_.update_poly_orderbook("cpc-btc-above-200000", {
        "yes_bids": [{"price": 0.40, "size": 1}, {"price": 0.60, "size": 2}],
        "yes_asks": [{"price": 0.70, "size": 1}, {"price": 0.50, "size": 3}],
    })
    book = bv_.consolidate("M", "200000")
    assert book is not None
    assert book.best_yes_bid().price == 0.60   # max, not the first element
    assert book.best_yes_ask().price == 0.50   # min, not the first element
    assert book.best_no_bid().price == 0.50    # max complement (1 - 0.50)
    assert book.best_no_ask().price == 0.40    # min complement (1 - 0.60)