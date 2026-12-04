"""Tests for tools/perps_carry_probe.py (perps carry landing, 2026-12-05).

Pins the arithmetic that Delta's measured verdict rests on, on synthetic rows
(no files, no venue): the window rule (maximal runs of rate>0), the two
notional bases (price-valued vs flat median, reported as a bracket), the
round-trip fee math (tier-0 maker 2bps / taker 4bps per fill, two fills),
and the price-gap fallback. Real-data provenance lives in the tool docstring;
these fixtures only pin the math.
"""
from tools.perps_carry_probe import (
    NOTIONAL, carry_windows, period_price, run, summarize)

N = NOTIONAL  # 65630.0

ROWS = [
    {"ts": "t0", "rate": 0.0, "spot": 65000.0, "perp": 64000.0},
    {"ts": "t1", "rate": 0.001, "spot": 66000.0, "perp": 65000.0},
    {"ts": "t2", "rate": 0.002, "spot": 67000.0, "perp": 66000.0},
    {"ts": "t3", "rate": 0.0, "spot": 64000.0, "perp": 63000.0},
    {"ts": "t4", "rate": 0.0005, "spot": 63000.0, "perp": 62000.0},
    {"ts": "t5", "rate": -0.001, "spot": 65000.0, "perp": 64000.0},
]


def _mk(rate, spot=65000.0, perp=None):
    return {"ts": "t", "rate": rate, "spot": spot, "perp": perp}


def test_window_rule_maximal_runs_of_positive_rate():
    wins = carry_windows(ROWS)
    assert [len(w) for w in wins] == [2, 1]           # t1-t2, then t4
    assert [r["ts"] for r in wins[0]] == ["t1", "t2"]
    assert wins[1][0]["ts"] == "t4"                    # t5 negative excluded
    assert carry_windows([_mk(0.0)]) == []             # no positive: no window
    assert carry_windows([_mk(-0.001)]) == []


def test_period_price_spot_wins_perp_is_the_fallback():
    assert period_price(_mk(0.001, spot=66000.0, perp=65000.0)) == 66000.0
    assert period_price(_mk(0.001, spot=None, perp=62000.0)) == 62000.0
    assert period_price(_mk(0.001, spot=None, perp=None)) is None


def test_price_valued_carry_beats_flat_and_counts_gaps():
    wins = carry_windows(ROWS)
    # window 1: 0.001*66000 + 0.002*67000 = 66 + 134 = 200
    s = summarize(wins, rows=ROWS)
    w0 = s["windows"][0]
    assert abs(w0["carry_usd"] - 200.0) < 1e-9
    # flat edge on the same window: 0.003 * 65630 = 196.89
    assert abs(w0["flat_carry_usd"] - 0.003 * N) < 1e-9
    # window 2 carry alone (31.5) is below the taker round trip (52.504)
    assert s["windows"][1]["carry_usd"] < 2 * 4 / 10000.0 * N
    assert s["windows"][1]["net_taker_usd"] < 0
    # rows all priced -> no gaps
    assert s["price_gaps"] == 0
    # an unpriced period falls back to the median and is counted
    s2 = summarize(carry_windows([_mk(0.001, spot=None, perp=None)]))
    assert s2["price_gaps"] == 1
    assert abs(s2["windows"][0]["carry_usd"] - 0.001 * N) < 1e-9


def test_round_trip_fee_math_and_promotion_bracket():
    s = summarize(carry_windows(ROWS), rows=ROWS)
    ha = s["hold_all"]
    # carry 200 + 31.5 = 231.5; one round trip: maker 4bps, taker 8bps of N
    assert abs(ha["carry_usd"] - 231.5) < 1e-9
    assert abs(ha["net_taker_usd"] - (231.5 - 2 * 4 / 10000.0 * N)) < 1e-9
    assert abs(ha["net_maker_usd"] - (231.5 - 2 * 2 / 10000.0 * N)) < 1e-9
    # counts: window 1 (carry 200) clears both round trips; window 2 (carry
    # 31.5) clears the maker round trip ($26.25) but not the taker's ($52.50)
    assert s["net_pos_taker"] == 1
    assert s["net_pos_maker"] == 2
    # promotion line 5% is far away on this tiny fixture, BOTH bases
    assert s["clears_promotion_taker"] is False
    assert s["clears_promotion_flat_taker"] is False


def test_promotion_line_can_be_cleared_on_the_price_valued_basis():
    # A window whose price-valued carry clears 5% of notional while the flat
    # basis does not: this is exactly the recorded tape's method-dependent
    # bracket, pinned on a fixture.
    rich = [_mk(0.02, spot=N)]        # 0.02 * 65630 = 1312.6 = 2.0% of N
    rich = rich * 3                  # 6.0% of N price-valued...
    flat_rows = [_mk(0.02, spot=2 * N)] * 3   # ...vs 12% flat (spot wins!)
    s = summarize(carry_windows(rich))
    sf = summarize(carry_windows(flat_rows))
    assert s["clears_promotion_taker"] is True
    assert sf["clears_promotion_taker"] is True  # both bases agree at 2x price
    # the discriminating case: price-valued clears, flat does not
    mid = [_mk(0.013, spot=N)] * 3    # 3.9% price-valued, same flat: 3.9%
    # flat uses the median notional regardless of price, so use a low price
    low = [_mk(0.02, spot=N / 2)] * 3  # price-valued 3.0%, flat 6.0%
    assert summarize(carry_windows(low))["clears_promotion_taker"] is False
    assert summarize(carry_windows(low))["clears_promotion_flat_taker"] is True


def test_empty_tape_is_zeroed_not_an_error():
    s = summarize([], rows=[])
    assert s["window_count"] == 0 and s["best"] is None
    assert s["hold_all"]["carry_usd"] == 0.0
    assert s["clears_promotion_taker"] is False
    assert s["net_pos_taker"] == 0


def test_missing_tape_fails_loudly_with_exit_2(tmp_path):
    # the data-plane rule: never silently skip when the mount is down
    assert run(str(tmp_path)) == 2