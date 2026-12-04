"""Deterministic unit tests for tools/honest_fill_simulator.py.

All fixtures are synthetic book events and prints with known outcomes; no
recorded market data is used here. The module never fabricates prints.
"""
import pytest

from tools.honest_fill_simulator import (
    DEFAULT_ORDER_SIZE, HORIZONS_S, ack_latency_ms, attribute_book_decrease,
    decay_curve, expiry_ms_from_ticker, find_entry, simulate_entry)

TICK = "KXBTC15M-31DEC031200-00"
EXP = expiry_ms_from_ticker(TICK)
assert EXP is not None
T0 = EXP - 600_000  # entry with 600s to expiry


def book(specs):
    """specs: [(dt_ms, bid, bid_sz, ask, ask_sz)] -> sorted event tuples."""
    return [(T0 + dt, b, bs, a, asz) for dt, b, bs, a, asz in specs]


def trades(specs):
    """specs: [(dt_ms, yes_equiv_price, size)] -> sorted print tuples."""
    return [(T0 + dt, p, s) for dt, p, s in specs]


def entry_at(dt=0, bid=80.0, q=100.0):
    return (0, bid, q, T0 + dt)


def test_expiry_parse_is_eastern_ticker_time():
    # 15:45 ET on 2026-12-03 == 20:45 UTC == 1796330700000 ms
    assert expiry_ms_from_ticker("KXBTC15M-26DEC031545-45") == 1796330700000
    assert expiry_ms_from_ticker("KXBTC15M-26DEC12BOGUS-45") is None
    assert expiry_ms_from_ticker(None) is None


def test_expiry_parse_covers_every_15m_series():
    # Alpha's 2026-12-04 measurement: the KXBTC15M-only regex returned None
    # for every KXETH15M/KXXRP15M ticker and the rows were silently dropped.
    assert expiry_ms_from_ticker("KXETH15M-26DEC031545-45") == 1796330700000
    assert expiry_ms_from_ticker("KXXRP15M-26DEC031545-45") == 1796330700000
    assert expiry_ms_from_ticker("KXSOL15M-26DEC031545-45") == 1796330700000
    # non-15m series and junk still rejected
    assert expiry_ms_from_ticker("KXBTC1H-26DEC031545-45") is None
    assert expiry_ms_from_ticker("KXETH15M-26DEC12BOGUS-45") is None


def test_ack_latency_default_and_env():
    assert ack_latency_ms({}) == 20.0
    assert ack_latency_ms({}) != ack_latency_ms(
        {"HONEST_FILL_ACK_LATENCY_MS": "50"})
    assert ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "50"}) == 50.0
    assert ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "junk"}) == 20.0


def test_find_entry_first_inband_with_tte_and_depth():
    ev = book([(-60_000, 60, 500, 62, 500),      # out of band
               (0, 80, 0, 82, 50),               # in band but no recorded depth
               (1_000, 75, 60, 77, 40),          # first qualifying entry
               (2_000, 80, 90, 82, 50)])
    got = find_entry(ev, TICK, band=(70, 85), tte_min=120)
    assert got == (2, 75, 60, T0 + 1_000)
    # tte filter: everything left has < 120s to expiry -> no entry
    late = book([(600_000 - 60_000, 80, 100, 82, 50)])
    assert find_entry(late, TICK, tte_min=120) is None
    # unparseable ticker -> no entry
    assert find_entry(ev, "NOT-A-TICKER") is None


def test_queue_partial_consumption_no_fill():
    # Q_ahead=100, size=25 -> need strictly more than 125 at <= 80.
    ev = book([(0, 80, 100, 82, 50)])
    pr = trades([(50, 80, 60), (150, 80, 60)])  # V=120 < 125
    row = simulate_entry(TICK, ev, pr, entry_at())
    assert not row["filled"] and row["fill_ts_ms"] is None
    assert row["consumed_at_fill"] == 120.0
    assert row["fill_class"] is None and row["expiry_pnl_c"] is None


def test_no_fill_when_volume_below_threshold_or_above_limit():
    ev = book([(0, 80, 100, 82, 50)])
    # prints above our limit never touch our queue
    pr = trades([(50, 81, 500), (150, 90, 500)])
    row = simulate_entry(TICK, ev, pr, entry_at())
    assert not row["filled"]
    # exactly equal is not strict: V == Q + size must NOT fill
    pr_eq = trades([(50, 80, 125)])
    assert not simulate_entry(TICK, ev, pr_eq, entry_at())["filled"]
    # one contract more fills at the crossing print
    pr_over = trades([(50, 80, 125), (150, 80, 1)])
    r = simulate_entry(TICK, ev, pr_over, entry_at())
    assert r["filled"] and r["fill_ts_ms"] == T0 + 150
    assert r["fill_price_c"] == 80.0
    # deeper sweeps (price < limit) also consume
    pr_deep = trades([(50, 78, 126)])
    assert simulate_entry(TICK, ev, pr_deep, entry_at())["filled"]


def test_ack_latency_delays_queue_entry():
    ev = book([(0, 80, 100, 82, 50)])
    pr = trades([(50, 80, 60), (150, 80, 60), (250, 80, 10)])  # V=130 > 125
    row = simulate_entry(TICK, ev, pr, entry_at(), ack_ms=100)
    # the +50ms print happened before we joined the queue; +150ms/+250ms count
    assert not row["filled"] and row["consumed_at_fill"] == 70.0
    row2 = simulate_entry(TICK, ev, pr, entry_at())  # default 20ms ack
    assert row2["filled"] and row2["fill_ts_ms"] == T0 + 250
    # env override path
    import os
    os.environ["HONEST_FILL_ACK_LATENCY_MS"] = "100"
    try:
        assert not simulate_entry(TICK, ev, pr, entry_at(), ack_ms=None)["filled"]
    finally:
        del os.environ["HONEST_FILL_ACK_LATENCY_MS"]


def test_cancellation_attribution_never_advances_queue():
    ev = book([(0, 80, 100, 82, 50), (20, 80, 40, 82, 50),   # depth -60, no prints
               (40, 80, 40, 82, 50)])
    pr = trades([(50, 80, 30)])                              # V=30 < 125
    q, dec, note = attribute_book_decrease(100.0, 100.0, 40.0, 0.0)
    assert (q, dec, note) == (100.0, 0.0, "behind")
    row = simulate_entry(TICK, ev, pr, entry_at())
    assert not row["filled"] and row["consumed_at_fill"] == 30.0
    # even an unexplained depth collapse to 1 does not fill us
    ev2 = book([(0, 80, 100, 82, 50), (20, 80, 1, 82, 50)])
    assert not simulate_entry(TICK, ev2, [], entry_at())["filled"]


def _filled_fixture(ack_ms=None):
    """Fill at +1502ms; mid 80 at fill, 78 at +1s, 82 at +5s, 84 at +30s."""
    ev = book([(0, 80, 100, 82, 50),
               (1_000, 80, 60, 82, 50),
               (2_000, 79, 200, 81, 200),   # first post-fill snapshot: mid 80
               (3_000, 77, 300, 79, 100),   # +1s: mid 78 -> -2 vs fill
               (7_000, 81, 300, 83, 100),   # +5s: mid 82 -> +2
               (32_000, 83, 300, 85, 100)])  # +30s: mid 84 -> +4
    pr = trades([(1_000, 80, 60), (1_501, 80, 60), (1_502, 80, 10)])
    return ev, pr


def test_fill_markout_horizons_and_classification():
    ev, pr = _filled_fixture()
    row = simulate_entry(TICK, ev, pr, entry_at())
    assert row["filled"] and row["fill_ts_ms"] == T0 + 1_502
    # mid at fill = 80 (first snapshot at/after the fill)
    assert row["mid_markout_1s_c"] == -2.0   # moved against us -> sweep
    assert row["mid_markout_5s_c"] == 2.0
    assert row["mid_markout_30s_c"] == 4.0
    assert row["mid_markout_60s_c"] is None  # no +60s snapshot recorded
    assert row["mid_ref_1s_c"] == 78.0
    assert row["fill_class"] == "informed_sweep"


def test_noise_and_unknown_classification():
    # +1s mid unchanged -> noise
    ev = book([(0, 80, 100, 82, 50),
               (2_000, 80, 100, 82, 50),
               (7_000, 80, 100, 82, 50)])
    pr = trades([(1_000, 80, 200)])
    row = simulate_entry(TICK, ev, pr, entry_at())
    assert row["filled"] and row["fill_class"] == "noise"
    assert row["mid_markout_1s_c"] == 0.0
    # no +1s snapshot at all -> unknown
    ev2 = book([(0, 80, 100, 82, 50), (300, 80, 100, 82, 50)])
    row2 = simulate_entry(TICK, ev2, trades([(100, 80, 200)]), entry_at())
    assert row2["filled"] and row2["fill_class"] == "unknown"
    assert row2["mid_markout_1s_c"] is None


def test_microprice_markout_uses_vwm_form():
    ev = book([(0, 80, 100, 82, 50),
               (1_000, 79, 200, 81, 200),   # at fill: vwm 80
               (2_000, 78, 300, 80, 100)])   # +1s: vwm 78.5
    pr = trades([(1_000, 80, 200)])
    row = simulate_entry(TICK, ev, pr, entry_at())
    # vwm = (bid*ask_sz + ask*bid_sz) / (bid_sz + ask_sz)
    vwm1 = (78 * 100 + 80 * 300) / 400.0
    vwm0 = (79 * 200 + 81 * 200) / 400.0
    assert row["micro_ref_1s_c"] == pytest.approx(vwm1, abs=1e-9)
    assert row["micro_markout_1s_c"] == pytest.approx(vwm1 - vwm0, abs=1e-9)


def test_end_to_end_known_outcome():
    ev, pr = _filled_fixture()
    row = simulate_entry(TICK, ev, pr, entry_at(),
                         fetch=lambda t: {"KXBTC15M-31DEC031200-00": "yes"}[t])
    assert row["ticker"] == TICK
    assert row["entry_price_c"] == 80.0
    assert row["queue_ahead"] == 100.0
    assert row["tte_at_entry_s"] == 600.0
    assert row["filled"] and row["fill_ts_ms"] == T0 + 1_502
    assert row["consumed_at_fill"] == 125.0
    assert row["fill_class"] == "informed_sweep"
    assert row["result"] == "yes"
    assert row["expiry_payout_c"] == 100.0
    assert row["expiry_pnl_c"] == 20.0

    rows = [row]
    curve = decay_curve(rows)
    assert set(curve) == {"informed_sweep"}
    c = curve["informed_sweep"]
    assert c["n"] == 1
    assert c["mid_1s_c"] == -2.0 and c["mid_5s_c"] == 2.0
    assert c["mid_30s_c"] == 4.0 and c["mid_60s_c"] is None
    assert c["hold_expiry_mean_pnl_c"] == 20.0 and c["hold_expiry_n"] == 1


def test_post_expiry_prints_do_not_fill():
    # A resting maker order settles at expiry: prints at/after expiry are not
    # ours to consume, even at price 0 (deep below our limit).
    ev = book([(0, 80, 100, 82, 50)])
    pr = trades([(50, 80, 100), (EXP - T0, 0, 10_000)])
    row = simulate_entry(TICK, ev, pr, entry_at())
    assert not row["filled"] and row["consumed_at_fill"] == 100.0


def test_no_fill_row_carries_no_decay():
    ev = book([(0, 80, 100, 82, 50)])
    row = simulate_entry(TICK, ev, trades([(50, 80, 10)]), entry_at(),
                         order_size=DEFAULT_ORDER_SIZE)
    assert not row["filled"]
    assert decay_curve([row]) == {}
    for h in HORIZONS_S:
        assert row["mid_markout_%gs_c" % h] is None
