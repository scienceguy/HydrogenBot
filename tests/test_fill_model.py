"""Unit tests for tools/fill_model.py (synthetic fixtures, known prints)."""
import pandas as pd

import pytest

from tools.fill_model import (simulate_fills, touch_fill_baseline,
                              summarize, RESULT_COLUMNS)

pytestmark = pytest.mark.data  # scans the recorded real-depth archives


def make_bbo():
    # Market A: bid enters band at 0.80 (ts 2.0), recorded s1 = 25, WIN.
    # Market B: bid in-band at 0.85 (ts 1.0), s1 = 0 -> queue-constant
    # fallback, LOSS.
    return pd.DataFrame({
        "market_id": ["A", "A", "B", "B"],
        "timestamp_ms": [1000, 2000, 1000, 2000],
        "yes_bid_p1": [0.70, 0.80, 0.85, 0.85],
        "yes_bid_s1": [0.0, 25.0, 0.0, 0.0],
        "secs_to_expiry": [600.0, 599.0, 600.0, 599.0],
        "outcome": [1, 1, 0, 0],
    })


def make_trades():
    return {
        # A, entry at ts 2.0: pre-entry print excluded; then 8 @0.80,
        # 5 @0.80, 50 @0.85 (above bid, no consumption), 100 @0.70
        # (sweep through our level, consumes). Queue 25 -> 17 -> 12 -> fill.
        "A": pd.DataFrame({
            "ts": [1.0, 2.5, 3.5, 4.0, 5.0],
            "price": [0.80, 0.80, 0.80, 0.85, 0.70],
            "size": [100.0, 8.0, 5.0, 50.0, 100.0],
        }),
        # B: single print at its bid of size 15.
        "B": pd.DataFrame({
            "ts": [1.5],
            "price": [0.85],
            "size": [15.0],
        }),
    }


def test_consumption_math_and_fallback():
    res = simulate_fills(make_bbo(), make_trades(),
                         queue_constants=(10, 25, 50))
    a = res[res.market_id == "A"].set_index("queue_constant")
    # Recorded s1=25 > 0 is used at every constant (fallback never fires):
    # 25 -> 17 -> 12, above-bid print ignored, sweep at 0.70 fills.
    assert a.loc[10, "filled"] and a.loc[25, "filled"] and a.loc[50, "filled"]
    assert (a.fill_ts == 5.0).all()
    # Market B has s1=0 -> queue-ahead falls back to the sweep constant:
    # 15-size print fills at qc=10 but not at 25/50.
    b = res[res.market_id == "B"].set_index("queue_constant")
    assert b.loc[10, "filled"] and b.loc[10, "fill_ts"] == 1.5
    assert not b.loc[25, "filled"] and not b.loc[50, "filled"]
    assert (b.queue_ahead_initial == b.index.astype(float)).all()
    assert len(res) == 6  # 2 markets x 3 constants


def test_first_inband_bid_and_columns():
    res = simulate_fills(make_bbo(), make_trades())
    a = res[res.market_id == "A"].iloc[0]
    assert a.entry_price == 0.80  # first in-band bid, not the first row (0.70)
    assert a.entry_ts == 2.0
    assert a.tte_at_entry == 599.0
    assert a.outcome == 1
    assert list(res.columns) == RESULT_COLUMNS


def test_market_without_trades_is_unfilled():
    res = simulate_fills(make_bbo(), {"A": make_trades()["A"]})
    assert not res[res.market_id == "B"].filled.any()
    assert res[res.market_id == "A"].filled.any()


def test_print_before_entry_does_not_consume():
    trades = {"A": pd.DataFrame({
        "ts": [1.0], "price": [0.80], "size": [100.0]})}
    res = simulate_fills(make_bbo(), trades)
    assert not res[res.market_id == "A"].filled.any()


def _rows(rows):
    return pd.DataFrame(rows, columns=RESULT_COLUMNS)


def test_asymmetry_reporting_and_rejection():
    # WON market fills, LOST market does not -> fill|LOST < fill|WON.
    res = _rows([
        ("W1", 0.80, True, 3.0, 1, 599.0, 25, 2.0, 25.0),
        ("W2", 0.82, False, None, 1, 599.0, 25, 2.0, 25.0),
        ("L1", 0.85, False, None, 0, 599.0, 25, 1.0, 25.0),
    ])
    s = summarize(res, {})[0]
    assert not s["asymmetry_ok"]
    # Flip: LOST fills, one WON does not -> 2407.16527 signature holds.
    res2 = _rows([
        ("W1", 0.80, False, None, 1, 599.0, 25, 2.0, 25.0),
        ("W2", 0.82, False, None, 1, 599.0, 25, 2.0, 25.0),
        ("L1", 0.85, True, 3.0, 0, 599.0, 25, 1.0, 25.0),
    ])
    s2 = summarize(res2, {})[0]
    assert s2["asymmetry_ok"]
    assert s2["p_fill_lost"] > s2["p_fill_won"]
    # Settlement PnL (maker fee 0 on KXBTC15M): 0 - 0.85 = -0.85.
    assert s2["settlement_pnl_per_contract"] == pytest.approx(-0.85)
    assert s2["n_filled_won"] == 0 and s2["n_filled_lost"] == 1


def test_touch_fill_baseline_fills_on_first_qualifying_print():
    base = touch_fill_baseline(make_bbo(), make_trades())
    got = base.set_index("market_id")
    assert got.loc["A", "filled"] and got.loc["A", "fill_ts"] == 2.5
    assert got.loc["B", "filled"] and got.loc["B", "fill_ts"] == 1.5
    assert (base.queue_constant == -1).all()
