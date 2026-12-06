"""Tests for tools/lip_scorer.py -- both reward rules, no network.

Kalshi rule: reference-price walk, discount^k per side, share arithmetic.
Polymarket rule: ((v - s) / v)^2 * size, two-sided minimum, $1 payout floor.
Retail payout economics: share rescale, $1 per-period minimum, timing
haircut, event-date parse and the post-mortem selection rules.
"""
import datetime

import pytest

from tools.lip_scorer import (
    HOLDING_REWARD_ANNUAL_PCT,
    MAKER_REBATE_BPS_BY_CATEGORY,
    TIMING_HAIRCUT_DEFAULT,
    event_date_from_market_id,
    kalshi_reference_price,
    kalshi_side,
    payout_adjusted_per_period,
    poly_adjusted_midpoint,
    poly_side,
    rank_surface,
    score_market,
    select_markets,
    share_at_size,
    visible_score_at_reference,
)

# A resting ladder, best-first, in dollars.
K_BIDS = [(0.46, 400.0), (0.45, 200.0), (0.44, 80.0), (0.43, 50.0), (0.42, 100.0)]
K_PROG = {"venue": "kalshi", "target_size_fp": 1000.0, "discount_factor_bps": 5000,
          "reward_per_day_usd": 20.0}
K_BOOK = {"yes": K_BIDS, "no": [(0.60, 300.0), (0.59, 150.0)]}
P_PROG = {"venue": "polymarket", "max_spread_cents": 3.5, "target_size_fp": 100.0,
          "reward_per_day_usd": 10.0}
P_BOOK = {"yes": {"bids": [[0.50, 500.0]], "asks": [[0.52, 500.0]]},
          "no": {"bids": [[0.48, 500.0]], "asks": [[0.50, 500.0]]}}


# ------------------------------------------------- reference-price walk ----
def test_reference_price_first_level_reaching_target_fifth():
    # need 1000/5 = 200; the 0.46 level alone holds 400 -> reference is 0.46
    assert kalshi_reference_price(K_BIDS, 1000.0) == 0.46


def test_reference_price_walks_past_small_levels():
    bids = [(0.46, 10.0), (0.45, 50.0), (0.44, 200.0)]
    assert kalshi_reference_price(bids, 1000.0) == 0.44  # 10+50 < 200 <= 10+50+200


def test_reference_price_none_when_target_zero_or_empty():
    assert kalshi_reference_price(K_BIDS, 0.0) is None
    assert kalshi_reference_price([], 1000.0) is None


def test_reference_price_none_when_book_never_fills_target_fifth():
    assert kalshi_reference_price([(0.46, 10.0)], 1000.0) is None


# ---------------------------------------------------- discount^k scoring ---
def test_kalshi_at_reference_scores_full_size():
    assert kalshi_side(0.46, 1000.0, K_BIDS, 1000.0, 0.5)[0] == 1000.0


def test_kalshi_two_ticks_worse_scores_discount_squared():
    assert kalshi_side(0.44, 1000.0, K_BIDS, 1000.0, 0.5)[0] == pytest.approx(250.0)


def test_kalshi_five_ticks_worse_scores_discount_fifth():
    assert kalshi_side(0.41, 1000.0, K_BIDS, 1000.0, 0.5)[0] == pytest.approx(
        1000.0 * 0.5 ** 5)


def test_kalshi_at_or_better_than_reference_is_full_size():
    assert kalshi_side(0.48, 500.0, K_BIDS, 1000.0, 0.5)[0] == 500.0


def test_kalshi_visible_score_is_sum_of_scored_levels():
    _ours, visible, ref = kalshi_side(0.46, 1000.0, K_BIDS, 1000.0, 0.5)
    # 400*1 + 200*0.5 + 80*0.25 + 50*0.125 + 100*0.0625 = 532.5
    assert visible == pytest.approx(532.5)
    assert ref == 0.46


def test_kalshi_side_returns_reference_when_target_unmet():
    ours, visible, ref = kalshi_side(0.46, 100.0, [(0.46, 10.0)], 1000.0, 0.5)
    assert (ours, visible, ref) == (0.0, 0.0, None)


# ----------------------------------------------------- side separation -----
def test_kalshi_sides_scored_separately():
    out = score_market("kalshi", K_PROG, K_BOOK, {"yes": (0.46, 1000.0),
                                                  "no": (0.60, 1000.0)})["sides"]
    assert out["yes"]["our_score"] == 1000.0
    # 400*1 + 200*0.5 + 80*0.25 + 50*0.125 + 100*0.0625 = 532.5
    assert out["yes"]["visible_score"] == pytest.approx(532.5)
    assert out["no"]["our_score"] == 1000.0
    assert out["no"]["visible_score"] == pytest.approx(375.0)   # 300*1 + 150*0.5


def test_kalshi_share_arithmetic_and_unexcluded_factor():
    out = score_market("kalshi", K_PROG, K_BOOK, {"yes": (0.46, 1000.0),
                                                  "no": (0.60, 1000.0)})
    assert out["share"] == pytest.approx(2000.0 / (2000.0 + 532.5 + 375.0))
    assert out["reward_per_day_usd"] == pytest.approx(
        out["share"] * 20.0)
    excluded = score_market("kalshi", K_PROG, K_BOOK,
                            {"yes": (0.46, 1000.0), "no": (0.60, 1000.0)},
                            unexcluded_share=0.5)
    assert excluded["reward_per_day_usd"] == pytest.approx(out["reward_per_day_usd"] / 2)


def test_kalshi_no_quotes_zero_share():
    out = score_market("kalshi", K_PROG, K_BOOK, {})
    assert out["share"] == 0.0
    assert out["reward_per_day_usd"] == 0.0


def test_kalshi_unknown_venue_rejected():
    with pytest.raises(ValueError):
        score_market("jupiter", K_PROG, K_BOOK, {})


# ----------------------------------------------------- Polymarket rule ----
def test_poly_adjusted_midpoint_from_size_cutoff():
    mid = poly_adjusted_midpoint([(0.50, 500.0)], [(0.52, 500.0)], 100.0)
    assert mid == 0.51
    # a level below the min size is excluded from the cutoff
    mid2 = poly_adjusted_midpoint([(0.49, 50.0), (0.50, 500.0)],
                                  [(0.52, 500.0)], 100.0)
    assert mid2 == 0.51


def test_poly_quadratic_score_at_midpoint_is_full_size():
    score, _vis, mid = poly_side(0.51, 100.0, [(0.50, 500.0)], [(0.52, 500.0)],
                                 3.5, 100.0)
    assert mid == 0.51
    assert score == pytest.approx(100.0)


def test_poly_quadratic_score_decays_with_distance():
    # bids 0.50 / asks 0.54 -> cutoff-adjusted midpoint 0.52; v = 0.035;
    # one tick (0.01) away -> ((0.035-0.01)/0.035)^2 * size
    score, _vis, mid = poly_side(0.51, 100.0, [(0.50, 500.0)], [(0.54, 500.0)],
                                 3.5, 100.0)
    assert mid == 0.52
    assert score == pytest.approx(((0.035 - 0.01) / 0.035) ** 2 * 100.0)


def test_poly_quadratic_zero_at_or_past_max_spread():
    # midpoint 0.51, v = 0.035: exactly v away scores 0; past v scores 0
    assert poly_side(0.545, 100.0, [(0.50, 500.0)], [(0.52, 500.0)],
                     3.5, 100.0)[0] == 0.0
    assert poly_side(0.56, 100.0, [(0.50, 500.0)], [(0.52, 500.0)],
                     3.5, 100.0)[0] == 0.0


def test_poly_two_sided_takes_minimum():
    out = score_market("polymarket", P_PROG, P_BOOK,
                       {"yes": (0.51, 100.0), "no": (0.50, 10.0)})
    yes = out["sides"]["yes"]["our_score"]
    no = out["sides"]["no"]["our_score"]
    # yes midpoint 0.51 -> s=0 -> full size; no midpoint 0.49 -> s=0.01
    assert yes == pytest.approx(100.0)
    assert no == pytest.approx(((0.035 - 0.01) / 0.035) ** 2 * 10.0)
    assert no < yes
    # our score is the weaker side (min), never the sum
    visible = out["sides"]["yes"]["visible_score"] + out["sides"]["no"]["visible_score"]
    assert out["reward_per_day_usd"] == pytest.approx(no / (no + visible) * 10.0)


def test_poly_single_side_still_scores():
    out = score_market("polymarket", P_PROG, P_BOOK, {"yes": (0.51, 100.0)})
    assert out["sides"]["yes"]["our_score"] == pytest.approx(100.0)
    assert "no" not in out["sides"]


def test_poly_dollar_minimum_payout_flag():
    cheap = dict(P_PROG, reward_per_day_usd=5.0)
    book = {"yes": {"bids": [[0.50, 500.0]], "asks": [[0.52, 500.0]]},
            "no": {"bids": [[0.48, 500.0]], "asks": [[0.50, 500.0]]}}
    out = score_market("polymarket", cheap, book, {"yes": (0.51, 100.0),
                                                   "no": (0.49, 100.0)})
    assert out["reward_per_day_usd"] < 1.0
    assert out["paid"] is False
    rich = dict(P_PROG, reward_per_day_usd=200.0)
    out2 = score_market("polymarket", rich, book, {"yes": (0.51, 100.0),
                                                   "no": (0.49, 100.0)})
    assert out2["reward_per_day_usd"] >= 1.0
    assert out2["paid"] is True


# ---------------------------------------------------------- ranking -------
def test_rank_surface_orders_by_reward_and_skips_books():
    rows = [{"market_id": "A", "venue": "kalshi", **K_PROG},
            {"market_id": "B", "venue": "kalshi",
             **dict(K_PROG, reward_per_day_usd=99.0)},
            {"market_id": "C", "venue": "kalshi", **K_PROG}]
    books = {"A": K_BOOK, "B": K_BOOK}  # C has no book -> skipped
    quotes = {"yes": (0.46, 1000.0), "no": (0.60, 1000.0)}
    ranked = rank_surface(rows, books, quotes)
    assert [r["market_id"] for r in ranked] == ["B", "A"]
    assert ranked[0]["reward_per_day_usd"] > ranked[1]["reward_per_day_usd"]


def test_rank_surface_mixed_venues():
    rows = [{"market_id": "K", "venue": "kalshi", **K_PROG},
            {"market_id": "P", "venue": "polymarket", **P_PROG}]
    books = {"K": K_BOOK, "P": P_BOOK}
    quotes = {"yes": (0.46, 1000.0), "no": (0.60, 1000.0)}
    ranked = rank_surface(rows, books, quotes)
    assert {r["venue"] for r in ranked} == {"kalshi", "polymarket"}


# ------------------------------------------------- recorded constants ----
def test_maker_rebate_constants_with_provenance():
    assert MAKER_REBATE_BPS_BY_CATEGORY == {
        "crypto": 2000, "sports": 1500, "finance": 5000, "default": 2500}


def test_holding_reward_constants_with_provenance():
    assert HOLDING_REWARD_ANNUAL_PCT == (3.25, 4.00)


def test_poly_family_rebate_lookup_crypto():
    prog = dict(P_PROG, family="crypto,15m")
    out = score_market("polymarket", prog, P_BOOK, {"yes": (0.51, 100.0)})
    assert out["maker_rebate_bps"] == 2000

# ------------------------------------- retail payout economics (2026-12-05) ----
# nickbitzis/kalshi-maker post-mortem lessons, modelled against the ranked
# surface (share = s/(s+V), $1 per-period minimum, ~4x timing haircut) and our
# own measured maker markout (-6.08c/contract, tools/honest_fill_simulator on
# KXETH15M, 25 fills).
def test_visible_score_at_reference_roundtrip():
    # share 0.4317 at size 1000 -> V = 1000*(1-s)/s, and s/(s+V) == share
    v = visible_score_at_reference(0.4317, 1000.0)
    assert v == pytest.approx(1000.0 * (1 - 0.4317) / 0.4317)
    assert share_at_size(0.4317, 1000.0, 1000.0) == pytest.approx(0.4317)


def test_share_at_size_is_smaller_at_retail_size():
    v_share = share_at_size(0.4317, 1000.0, 25.0)
    far_share = share_at_size(0.0311, 1000.0, 25.0)
    assert v_share == pytest.approx(25.0 / (25.0 + 1000.0 * (1 - 0.4317) / 0.4317))
    assert v_share > far_share


def test_share_at_size_falls_back_when_unresolvable():
    assert share_at_size(None, 1000.0, 25.0) is None
    assert share_at_size(1.0, 1000.0, 25.0) == 1.0


def test_payout_minimum_zeroes_sub_dollar_periods():
    assert payout_adjusted_per_period(0.99) == 0.0
    assert payout_adjusted_per_period(1.0) == 1.0
    assert payout_adjusted_per_period(0.0) == 0.0


def test_payout_timing_haircut_applies_after_minimum():
    assert payout_adjusted_per_period(8.0, timing_haircut=TIMING_HAIRCUT_DEFAULT) == 2.0
    assert payout_adjusted_per_period(8.0, timing_haircut=1.0) == 8.0


def test_event_date_parsed_from_ticker_suffix():
    assert event_date_from_market_id("KXBNBMINMON-BNB-26DEC31-48000") == datetime.date(2026, 12, 31)
    assert event_date_from_market_id("KXTXOIL-27MAR31-T5.8") == datetime.date(2027, 3, 31)
    assert event_date_from_market_id("garbage") is None


def _family_row(mid, per_day, days, series=None, family="crypto", share=None):
    return {"market_id": mid, "series_id": series or mid.split("-")[0], "family": family,
            "reward_per_day_usd": per_day, "period_days": days,
            "share_at_reference": share, "reference_size": 1000.0}


def test_select_markets_skips_news_family_and_close_soon():
    rows = [_family_row("KXSEC-X-26DEC31-1", 100.0, 4.0, family="politics"),
            _family_row("KXNEWYEAR-26DEC07-1", 100.0, 4.0)]
    kept, rejected = select_markets(rows, now="2026-12-05", min_per_period_usd=2.0)
    assert kept == []
    reasons = {r["market_id"]: r["reason"] for r in rejected}
    assert reasons["KXSEC-X-26DEC31-1"] == "news family"
    assert reasons["KXNEWYEAR-26DEC07-1"].startswith("closes soon")


def test_select_markets_one_per_event_keeps_best():
    rows = [_family_row("KXSERIES-26DEC31-A", 10.0, 4.0),
            _family_row("KXSERIES-26DEC31-B", 20.0, 4.0)]
    kept, rejected = select_markets(rows, now="2026-12-05", min_per_period_usd=2.0,
                                    timing_haircut=1.0)
    assert [r["market_id"] for r in kept] == ["KXSERIES-26DEC31-B"]
    assert any(r["reason"] == "duplicate event" for r in rejected)


def test_select_markets_retail_size_fails_the_two_dollar_floor():
    # the real ranked family market: $11.02/day at share 0.4317 and size 1000
    row = _family_row("KXBNBMINMON-BNB-26DEC31-48000", 25.5349, 3.9162,
                      series="KXBNBMINMON", share=0.4317)
    kept, rejected = select_markets(rows=[row], now="2026-12-05", min_per_period_usd=2.0,
                                    timing_haircut=TIMING_HAIRCUT_DEFAULT, our_size=25)
    assert kept == []
    assert rejected[0]["reason"].startswith("under $2.00/period")
    # at the reference size the same row would have cleared the floor
    kept_ref, _ = select_markets(rows=[row], now="2026-12-05", min_per_period_usd=2.0,
                                 timing_haircut=TIMING_HAIRCUT_DEFAULT, our_size=1000)
    assert [r["market_id"] for r in kept_ref] == ["KXBNBMINMON-BNB-26DEC31-48000"]
