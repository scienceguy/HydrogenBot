"""Phi bracket fixture tests for tools/honest_fill_simulator.py (2026-12-04).

The bracket discipline (TASK_LEDGER landing: the marketmaker.cc fill-model
ladder): a maker strategy is deployable only if it survives the CONSERVATIVE
edge, so every backtest must report [phi=0, phi=1] instead of a point
estimate. These fixtures pin BOTH edges to the SAME recorded input:

  fixture A: phi=0 DENIES a fill, phi=1 GRANTS it (unexplained level decrease
             D=60 with prints P=30 inside the interval -> phi*max(D-P,0)=30
             contracts of queue advance that turn a non-fill into a fill).
  fixture B: phi=0 GRANTS a fill, phi=1 cannot deny it (prints already exceed
             Q_ahead + size, so the bracket is one-sided and phi only moves
             the fill ts earlier).

phi=0.5 lands strictly between the edges (fill ts is the phi=1 ts, the same
print, but never earlier; no fill is manufactured without prints). phi is
clamped to [0,1] and the default (no phi argument) is bit-identical to the
pre-bracket conservative behavior.
"""
from tools.honest_fill_simulator import (
    DEFAULT_ORDER_SIZE, attribute_book_decrease, expiry_ms_from_ticker,
    find_entry, simulate_entry)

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


def bracket_fixture():
    """phi=0 NO FILL / phi=1 FILL on one recorded book+tape.

    Q_ahead=100, size=25 -> phi=0 needs strictly >125 printed at <=80; the
    tape prints 30 (+50ms) + 70 (+150ms) = 100. At +100ms the level size
    drops 100 -> 40 (D=60) with P=30 printed inside the interval, so at phi=1
    the queue advances by 30 (phi*max(D-P,0)) to Q_eff=70 and 100 > 70+25=95
    fills at the +150ms print. At phi=0 no fill at all.
    """
    ev = book([(0, 80, 100, 82, 50),      # t0: Q_ahead=100, level size 100
               (100, 80, 40, 82, 50),     # D=60, interval prints P=30
               (2_000, 80, 40, 82, 50)])  # post-fill reference snapshot
    pr = trades([(50, 80, 30), (150, 80, 70)])
    return ev, pr


def test_attribute_book_decrease_bracket_edges():
    # phi=0: unchanged conservative edge (cancels attributed behind us)
    assert attribute_book_decrease(100.0, 100.0, 40.0, 0.0) == (
        100.0, 0.0, "behind")
    # prints explain the decrease: no residual, no advance even at phi=1
    assert attribute_book_decrease(100.0, 100.0, 40.0, 60.0, phi=1.0) == (
        100.0, 0.0, "behind")
    # mixed: D=60, P=30 -> residual 30 advances the queue only when phi>0
    assert attribute_book_decrease(100.0, 100.0, 40.0, 30.0, phi=0.0) == (
        100.0, 0.0, "behind")
    assert attribute_book_decrease(100.0, 100.0, 40.0, 30.0, phi=1.0) == (
        70.0, 30.0, "ahead")
    assert attribute_book_decrease(100.0, 100.0, 40.0, 30.0, phi=0.5) == (
        85.0, 15.0, "ahead")
    # an increase at our level joins behind us: never advances
    assert attribute_book_decrease(100.0, 100.0, 140.0, 0.0, phi=1.0) == (
        100.0, 0.0, "behind")
    # phi clamped to [0,1]: the bracket is the whole admissible range
    assert attribute_book_decrease(100.0, 100.0, 40.0, 0.0, phi=5.0) == (
        40.0, 60.0, "ahead")
    assert attribute_book_decrease(100.0, 100.0, 40.0, 0.0, phi=-1.0) == (
        100.0, 0.0, "behind")


def test_bracket_phi0_denies_phi1_grants_same_input():
    ev, pr = bracket_fixture()
    r0 = simulate_entry(TICK, ev, pr, entry_at(), phi=0.0)
    r1 = simulate_entry(TICK, ev, pr, entry_at(), phi=1.0)
    # the conservative edge denies the fill; the optimistic edge grants it
    assert not r0["filled"] and r0["consumed_at_fill"] == 100.0
    assert r0["fill_ts_ms"] is None and r0["phi"] == 0.0
    assert r1["filled"] and r1["fill_ts_ms"] == T0 + 150
    assert r1["fill_price_c"] == 80.0 and r1["phi"] == 1.0
    # the fill is still a print-consumption fill, not a manufactured one
    assert r1["consumed_at_fill"] == 100.0
    # monotone (never sparser) in phi: 0.5 advances only 0.5*30=15 to
    # Q_eff=85 -> needs >110 printed but only 100 exists, so the mid-bracket
    # still denies; fills are non-decreasing in phi, never the reverse.
    rh = simulate_entry(TICK, ev, pr, entry_at(), phi=0.5)
    assert not rh["filled"] and rh["consumed_at_fill"] == 100.0


def test_default_phi_is_bit_identical_to_conservative_edge():
    ev, pr = bracket_fixture()
    dflt = simulate_entry(TICK, ev, pr, entry_at())
    assert dflt["phi"] == 0.0 and not dflt["filled"]
    assert dflt["fill_ts_ms"] is None and dflt["consumed_at_fill"] == 100.0
    # and on a case both edges fill, the default row matches phi=0 exactly
    ev2 = book([(0, 80, 100, 82, 50), (100, 80, 40, 82, 50),
                (2_000, 80, 40, 82, 50)])
    pr2 = trades([(50, 80, 30), (150, 80, 100)])  # V=130 > 125 at both edges
    a = simulate_entry(TICK, ev2, pr2, entry_at())
    b = simulate_entry(TICK, ev2, pr2, entry_at(), phi=0.0)
    assert a["fill_ts_ms"] == b["fill_ts_ms"] == T0 + 150
    assert a["consumed_at_fill"] == b["consumed_at_fill"] == 125.0


def test_bracket_phi_cannot_fill_before_the_queue_is_drained():
    # phi=1 shrinks Q_ahead to 0 but a fill still needs prints: with NO prints
    # at <= limit the optimistic edge manufactures nothing.
    ev = book([(0, 80, 100, 82, 50), (100, 80, 1, 82, 50)])
    assert not simulate_entry(TICK, ev, [], entry_at(), phi=1.0)["filled"]
    # prints above our limit never touch the queue even at phi=1
    pr_above = trades([(50, 81, 500), (150, 90, 500)])
    assert not simulate_entry(TICK, ev, pr_above, entry_at(),
                              phi=1.0)["filled"]
    # a print BEFORE the ack-latency delta is not ours even at phi=1
    assert not simulate_entry(TICK, ev, trades([(10, 80, 400)]), entry_at(),
                              ack_ms=100, phi=1.0)["filled"]


def test_bracket_only_our_level_sizes_attribute():
    # best bid away from our limit -> depth at our level unobserved -> no
    # attributed decrease at either edge.
    ev = book([(0, 80, 100, 82, 50), (100, 79, 1, 81, 50),
               (200, 80, 40, 82, 50)])
    pr = trades([(50, 80, 30), (150, 78, 70)])
    assert not simulate_entry(TICK, ev, pr, entry_at(), phi=1.0)["filled"]
    # same decrease observed AT our limit is attributed (bracket fires)
    ev2 = book([(0, 80, 100, 82, 50), (100, 80, 40, 82, 50)])
    assert simulate_entry(TICK, ev2, pr, entry_at(), phi=1.0)["filled"]


def test_bracket_entry_uses_recorded_depth_only():
    # find_entry unchanged: no recorded depth -> no entry at either edge
    ev = book([(0, 80, 0, 82, 50)])
    assert find_entry(ev, TICK, band=(70, 85), tte_min=120) is None
    # a simulated row with zero recorded queue still needs prints to fill
    row = simulate_entry(TICK, ev, [], (0, 80.0, 0.0, T0), phi=1.0)
    assert not row["filled"]
    assert DEFAULT_ORDER_SIZE == 25.0