"""GAP100-21: edge/boundary tests for tools/lip_scorer.py public symbols.

Scope: the six symbols the audit named - kalshi_reference_price, kalshi_side,
poly_adjusted_midpoint, poly_side, score_market, rank_surface - exercised at
the edges the existing tests/test_lip_scorer.py does not pin: exact vs just-
below reference boundaries, zero-size levels in the visible book, zero/negative
sizes and prices, one-sided/crossed/empty Polymarket books, min_size 0 vs
above every level, the rewards_min_size fallback, rebate lookup by family,
the rank default venue / stable ties / missing-book skip / explicit None venue.

Two characterizations are recorded with GAP: because they are observable
current behaviour that may be a real gap rather than intended:
  * a zero discount scores nothing even at the reference level
    (lip_score(0, 0, size) == 0), and
  * score_market("polymarket", ...) ignores unexcluded_share (the Kalshi path
    applies it), so the shared docstring rule is not uniform across venues.

DRY only: pure arithmetic on fixtures, no network/keys/services or production
edits. The books/programs are plain dicts; lip_score is the repo helper.
"""
from __future__ import annotations

import pytest

from tools.lip_scorer import (
    MAKER_REBATE_BPS_BY_CATEGORY,
    kalshi_reference_price,
    kalshi_side,
    poly_adjusted_midpoint,
    poly_side,
    rank_surface,
    score_market,
)

# A Kalshi ladder, best-first, in dollars; target 1000 -> reference 0.46.
K_BIDS = [(0.46, 400.0), (0.45, 200.0), (0.44, 80.0), (0.43, 50.0), (0.42, 100.0)]
K_PROG = {"target_size_fp": 1000.0, "discount_factor_bps": 5000,
          "reward_per_day_usd": 20.0}
K_BOOK = {"yes": K_BIDS, "no": [(0.60, 300.0), (0.59, 150.0)]}


# ------------------------------------------------- kalshi_reference_price ----


def test_kalshi_reference_price_boundary_is_inclusive():
    # need 10 and the single level holds exactly 10 -> that level is the ref.
    assert kalshi_reference_price([(100.0, 10.0)], 50.0) == 100.0


def test_kalshi_reference_price_just_below_boundary_returns_none():
    # 9.99 < 10, so the book never reaches target/5.
    assert kalshi_reference_price([(100.0, 9.99)], 50.0) is None


def test_kalshi_reference_price_ignores_zero_size_levels():
    # the zero-size level adds nothing; the reference is the first level that
    # actually reaches the fifth with real size
    assert kalshi_reference_price([(100.0, 0.0), (99.0, 10.0)], 50.0) == 99.0


def test_kalshi_reference_price_huge_target_returns_none():
    assert kalshi_reference_price([(100.0, 1.0)], 10**9) is None


def test_kalshi_reference_price_float_target_and_int_sizes():
    # need 3.0; int sizes are accepted and the float target lands exactly.
    assert kalshi_reference_price([(100, 3), (99, 3)], 15.0) == 100


# --------------------------------------------------------------- kalshi_side --


def test_kalshi_side_zero_our_size_returns_zero_with_reference():
    ours, visible, ref = kalshi_side(100.0, 0.0, [(100.0, 10.0)], 50.0, 0.5)
    assert (ours, visible) == (0.0, 0.0)
    assert ref == 100.0            # the reference is still resolved


def test_kalshi_side_none_our_price_returns_zero_with_reference():
    ours, visible, ref = kalshi_side(None, 5.0, [(100.0, 10.0)], 50.0, 0.5)
    assert (ours, visible) == (0.0, 0.0)
    assert ref == 100.0


def test_kalshi_side_excludes_zero_size_levels_from_visible():
    # ref is 99 (the zero-size 100 level cannot reach the fifth); our price
    # 100 is better than the ref so it scores full; visible must be only the
    # real 99 level, not the zero-size 100 level.
    ours, visible, ref = kalshi_side(100.0, 5.0,
                                    [(100.0, 0.0), (99.0, 10.0)], 50.0, 0.5)
    assert (ours, visible, ref) == (5.0, 10.0, 99.0)


def test_kalshi_side_zero_discount_scores_nothing_including_reference():
    # GAP (observed, possibly intended degenerate config): lip_score(0, ticks,
    # size) is 0 even at ticks 0, so a 0 discount zeroes our score AND the
    # visible book instead of scoring the reference level at full size.
    ours, visible, ref = kalshi_side(99.0, 5.0, [(99.0, 10.0)], 50.0, 0.0)
    assert (ours, visible, ref) == (0.0, 0.0, 99.0)


# ----------------------------------------------------- poly_adjusted_midpoint --


def test_poly_adjusted_midpoint_one_sided_book():
    assert poly_adjusted_midpoint([(99.0, 5.0)], [], 1.0) == 99.0
    assert poly_adjusted_midpoint([], [(101.0, 5.0)], 1.0) == 101.0


def test_poly_adjusted_midpoint_both_empty_is_none():
    assert poly_adjusted_midpoint([], [], 1.0) is None


def test_poly_adjusted_midpoint_crossed_book_averages_best_levels():
    # crossed book (bid above ask) still averages the best qualifying levels.
    assert poly_adjusted_midpoint([(100.0, 5.0)], [(99.0, 5.0)], 1.0) == 99.5


def test_poly_adjusted_midpoint_zero_min_size_includes_zero_size_level():
    # min_size 0 admits a zero-size level, unlike the default cutoff.
    assert poly_adjusted_midpoint([(100.0, 0.0)], [(102.0, 5.0)], 0.0) == 101.0


def test_poly_adjusted_midpoint_all_levels_below_cutoff_is_none():
    assert poly_adjusted_midpoint([(100.0, 0.5)], [(102.0, 0.5)], 1.0) is None


# --------------------------------------------------------------- poly_side ----


def test_poly_side_nonpositive_max_spread_returns_none():
    bids, asks = [(0.4, 5.0)], [(0.6, 5.0)]
    assert poly_side(0.5, 10.0, bids, asks, 0, 1.0) == (0.0, 0.0, None)
    assert poly_side(0.5, 10.0, bids, asks, -5, 1.0) == (0.0, 0.0, None)


def test_poly_side_none_our_price_returns_visible_only():
    score, visible, mid = poly_side(None, 10.0, [(0.4, 5.0)], [(0.6, 5.0)],
                                   20, 1.0)
    assert score == 0.0
    assert mid == 0.5
    assert visible == pytest.approx(2.5)      # the book still scores, we do not


def test_poly_side_zero_our_size_returns_visible_only():
    score, visible, mid = poly_side(0.5, 0.0, [(0.4, 5.0)], [(0.6, 5.0)],
                                   20, 1.0)
    assert score == 0.0
    assert mid == 0.5
    assert visible == pytest.approx(2.5)


def test_poly_side_no_book_returns_none():
    assert poly_side(0.5, 10.0, [], [], 20, 1.0) == (0.0, 0.0, None)


# ------------------------------------------------------------- score_market ----


def test_score_market_kalshi_empty_book_or_missing_side_is_zero():
    for book in ({"yes": [], "no": []}, {}):
        out = score_market("kalshi", K_PROG, book,
                           {"yes": (100.0, 5.0), "no": (100.0, 5.0)})
        assert out["share"] == 0.0
        assert out["reward_per_day_usd"] == 0.0
        assert set(out["sides"]) == {"yes", "no"}


def test_score_market_poly_rebate_lookup_finance_and_default():
    book = {"yes": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]},
            "no": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]}}
    quotes = {"yes": (0.5, 500), "no": (0.5, 500)}
    finance = score_market("polymarket",
                           {"target_size_fp": 100, "max_spread_cents": 20,
                            "reward_per_day_usd": 100.0, "family": "finance"},
                           book, quotes)
    assert finance["maker_rebate_bps"] == 5000
    default = score_market("polymarket",
                           {"target_size_fp": 100, "max_spread_cents": 20,
                            "reward_per_day_usd": 100.0, "family": "weather"},
                           book, quotes)
    assert default["maker_rebate_bps"] == MAKER_REBATE_BPS_BY_CATEGORY["default"]
    assert default["maker_rebate_bps"] == 2500


def test_score_market_poly_missing_no_side_zeroes_only_that_side():
    book = {"yes": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]}}   # no "no"
    out = score_market("polymarket",
                       {"target_size_fp": 100, "max_spread_cents": 20,
                        "reward_per_day_usd": 100.0},
                       book, {"yes": (0.5, 500), "no": (0.5, 500)})
    assert out["sides"]["no"] == {"our_score": 0.0, "visible_score": 0.0}
    assert out["sides"]["yes"]["our_score"] == 500.0


def test_score_market_poly_ignores_unexcluded_share_GAP():
    # GAP (observed): the Polymarket path does not apply unexcluded_share, so
    # the reward is identical at 1.0 and 0.5 while the Kalshi path halves it.
    prog = {"target_size_fp": 100, "max_spread_cents": 20,
            "reward_per_day_usd": 100.0, "family": "crypto"}
    book = {"yes": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]},
            "no": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]}}
    quotes = {"yes": (0.5, 500), "no": (0.5, 500)}
    full = score_market("polymarket", prog, book, quotes)
    half = score_market("polymarket", prog, book, quotes, unexcluded_share=0.5)
    assert full["reward_per_day_usd"] == pytest.approx(
        half["reward_per_day_usd"])
    assert half["share"] == pytest.approx(full["share"])


def test_score_market_poly_rewards_min_size_fallback():
    book = {"yes": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]},
            "no": {"bids": [[0.4, 500]], "asks": [[0.6, 500]]}}
    quotes = {"yes": (0.5, 500), "no": (0.5, 500)}
    # no target_size_fp: min size comes from rewards_min_size; 500 < 1000
    excluded = score_market("polymarket",
                            {"max_spread_cents": 20, "rewards_min_size": 1000,
                             "reward_per_day_usd": 100.0},
                            book, quotes)
    assert excluded["sides"]["yes"]["our_score"] == 0.0
    # ... but 500 >= 100 includes it
    included = score_market("polymarket",
                           {"max_spread_cents": 20, "rewards_min_size": 100,
                            "reward_per_day_usd": 100.0},
                           book, quotes)
    assert included["sides"]["yes"]["our_score"] == 500.0


# ------------------------------------------------------------- rank_surface ----


def test_rank_surface_default_venue_kalshi_when_venue_absent():
    rows = [{"market_id": "m1", "reward_per_day_usd": 5.0}]
    ranked = rank_surface(rows, {"m1": K_BOOK}, {})
    assert len(ranked) == 1
    assert ranked[0]["venue"] == "kalshi"


def test_rank_surface_ties_keep_input_order():
    rows = [{"market_id": "a", "reward_per_day_usd": 5.0},
            {"market_id": "b", "reward_per_day_usd": 5.0},
            {"market_id": "c", "venue": "polymarket", "reward_per_day_usd": 1.0}]
    books = {"a": K_BOOK, "b": K_BOOK, "c": K_BOOK}
    ranked = rank_surface(rows, books, {})
    assert [r["market_id"] for r in ranked] == ["a", "b", "c"]
    rewards = [r["reward_per_day_usd"] for r in ranked]
    assert rewards == sorted(rewards, reverse=True)


def test_rank_surface_empty_rows_returns_empty():
    assert rank_surface([], {"m1": K_BOOK}, {}) == []


def test_rank_surface_skips_rows_without_a_book():
    rows = [{"market_id": "m1", "reward_per_day_usd": 5.0},
            {"market_id": "nope", "reward_per_day_usd": 100.0}]
    ranked = rank_surface(rows, {"m1": K_BOOK}, {})
    assert [r["market_id"] for r in ranked] == ["m1"]


def test_rank_surface_explicit_none_venue_raises_VALUE_error():
    # GAP/robustness: the default applies only when the key is absent, not
    # when it is explicitly None.
    with pytest.raises(ValueError, match="unknown venue"):
        rank_surface([{"market_id": "n", "venue": None,
                       "reward_per_day_usd": 1.0}], {"n": K_BOOK}, {})


def test_rank_surface_unexcluded_share_reaches_the_kalshi_path():
    rows = [{"market_id": "m1", "reward_per_day_usd": 20.0}]
    full = rank_surface(rows, {"m1": K_BOOK}, {}, unexcluded_share=1.0)
    half = rank_surface(rows, {"m1": K_BOOK}, {}, unexcluded_share=0.5)
    assert half[0]["reward_per_day_usd"] == pytest.approx(
        full[0]["reward_per_day_usd"] / 2)