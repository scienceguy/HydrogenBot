#!/usr/bin/env python3
"""GAP62-02: unit tests for scripts/multifactor_backtest.py::run_simulation.

Pure fixtures: synthetic polars frames with ask_c/win/open_ts/minute. No data
loading, no network, no keys. DRY-only, read-only.

Covers:
  * constants and lookup tables
  * empty frame -> zeros
  * single win/loss at 50c for full/half allocation (fee 2c at 50c)
  * breakeven at 99c (fee 1c) and 100c (fee 0)
  * 1c price -> many contracts, win adds contracts (not 100x)
  * loop break when balance < 0.01 (including the mid-sequence stop)
  * max drawdown 1.0 on a full round-trip loss
  * input sort order does not change the result
  * start capital below one cent -> zero trades, zero winrate
  * alloc floor of one cent (alloc_pct 0)
  * min-lot fallback with out-of-band ask_c > 100 (dead for 0..100)
"""
from __future__ import annotations

import sys

import polars as pl
import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/scripts")

import multifactor_backtest as mfb  # noqa: E402

SCHEMA = {
    "ask_c": pl.Float64,
    "win": pl.Boolean,
    "open_ts": pl.Int64,
    "minute": pl.Int64,
}


def _frame(rows):
    return pl.DataFrame(rows, schema=SCHEMA, orient="row")


def _row(ask, win, ts):
    return {"ask_c": float(ask), "win": bool(win), "open_ts": ts, "minute": 0}


def _run(rows, start_capital=0.23, alloc_pct=1.0):
    return mfb.run_simulation(
        _frame(rows), start_capital=start_capital, alloc_pct=alloc_pct
    )


class TestConstants:
    def test_fee_rate(self):
        assert mfb.FEE_RATE == 0.07

    def test_windows_table(self):
        assert len(mfb.WINDOWS) == 7
        assert mfb.WINDOWS[0] == ("early_1_5", 1, 5)
        assert mfb.WINDOWS[-1] == ("micro_13.5_14.8", 13, 15)

    def test_bands_table(self):
        assert len(mfb.BANDS) == 4
        assert mfb.BANDS[0] == ("band_85_99", 85, 99)
        assert mfb.BANDS[-1] == ("band_95_99", 95, 99)

    def test_margins_universes_allocations(self):
        assert mfb.MARGINS == [0.01, 0.02, 0.03, 0.04]
        assert mfb.UNIVERSES == ["majors", "all"]
        assert mfb.ALLOC_PCTS == [0.25, 0.50, 0.75, 1.00]


class TestEmptyAndGuards:
    def test_empty_frame_returns_zeros(self):
        assert mfb.run_simulation(_frame([])) == (0.0, 0.0, 0.0, 0)

    def test_empty_frame_with_schema_only_returns_zeros(self):
        empty = pl.DataFrame(schema={"ask_c": pl.Float64, "win": pl.Boolean})
        assert mfb.run_simulation(empty) == (0.0, 0.0, 0.0, 0)

    def test_start_below_one_cent_trades_nothing(self):
        bal, dd, wr, n = _run([_row(50.0, True, 0)], start_capital=0.005)
        assert (bal, dd, wr, n) == (0.005, 0.0, 0.0, 0)

    def test_loop_breaks_when_balance_below_one_cent(self):
        # 99c loss at full allocation spends the whole $0.23 -> balance 0.0,
        # so the next row must break rather than continue.
        bal, dd, wr, n = _run([_row(99.0, False, 0), _row(50.0, True, 1)])
        assert (bal, dd, wr, n) == (0.0, 1.0, 0.0, 1)


class TestSingleTrades:
    def test_single_win_fifty_cents_full_allocation(self):
        # fee 2c, cost 0.52; 0.23/0.52 -> 0.44 contracts -> 0.2288 spend
        bal, dd, wr, n = _run([_row(50.0, True, 0)])
        assert bal == pytest.approx(0.4412, abs=1e-9)
        assert dd == 0.0
        assert wr == 1.0
        assert n == 1

    def test_single_win_fifty_cents_half_allocation(self):
        bal, dd, wr, n = _run([_row(50.0, True, 0)], alloc_pct=0.5)
        assert bal == pytest.approx(0.3356, abs=1e-9)
        assert dd == 0.0
        assert wr == 1.0
        assert n == 1

    def test_larger_allocation_compounds_more(self):
        full = _run([_row(50.0, True, 0)], alloc_pct=1.0)[0]
        half = _run([_row(50.0, True, 0)], alloc_pct=0.5)[0]
        assert full > half

    def test_single_loss_fifty_cents_full_allocation(self):
        bal, dd, wr, n = _run([_row(50.0, False, 0)])
        assert bal == pytest.approx(0.0012, abs=1e-9)
        assert wr == 0.0
        assert n == 1
        assert dd == pytest.approx(0.994783, abs=1e-6)

    @pytest.mark.parametrize("ask", [99.0, 100.0])
    def test_breakeven_at_ninety_nine_and_hundred_cents(self, ask):
        # 99c: fee 1c -> cost 1.00; 100c: fee 0c -> cost 1.00. Both return
        # the full starting capital on a win (0.23 contracts at $1.00).
        bal, dd, wr, n = _run([_row(ask, True, 0)])
        assert bal == pytest.approx(0.23, abs=1e-12)
        assert dd == 0.0
        assert wr == 1.0
        assert n == 1

    def test_one_cent_price_win_multiples_contracts(self):
        # fee 1c at 1c -> cost 0.02; 0.23/0.02 -> 11.5 contracts, all won
        bal, dd, wr, n = _run([_row(1.0, True, 0)])
        assert bal == pytest.approx(11.5, abs=1e-12)
        assert wr == 1.0
        assert n == 1


class TestSequences:
    def test_loop_stops_after_balance_drops_below_one_cent(self):
        # win 50 -> 0.4412; loss 50 -> 0.0044 (below the 0.01 floor), so the
        # third row is not traded: n stays 2 and the winrate is 0.5.
        bal, dd, wr, n = _run(
            [_row(50.0, True, 0), _row(50.0, False, 1), _row(50.0, True, 2)]
        )
        assert n == 2
        assert bal == pytest.approx(0.0044, abs=1e-9)
        assert wr == 0.5
        assert dd == pytest.approx(0.990027, abs=1e-6)

    def test_max_drawdown_one_on_full_round_trip_loss(self):
        # 1c price: 11.5 contracts won (balance 11.5), then the full balance
        # is re-bought and lost -> final 0.0 and max drawdown 1.0.
        bal, dd, wr, n = _run([_row(1.0, True, 0), _row(1.0, False, 1)])
        assert bal == 0.0
        assert dd == 1.0
        assert wr == 0.5
        assert n == 2

    def test_sort_order_does_not_change_result(self):
        rows = [
            _row(50.0, True, 0),
            _row(50.0, False, 1),
            _row(1.0, True, 2),
        ]
        shuffled = [rows[2], rows[0], rows[1]]
        assert _run(rows) == _run(shuffled)

    def test_winrate_and_counts_across_three_trades(self):
        # only two trades execute (the third is blocked by the 0.01 floor),
        # one win and one loss -> 0.5.
        _, _, wr, n = _run(
            [_row(50.0, True, 0), _row(50.0, False, 1), _row(1.0, True, 2)]
        )
        assert n == 2
        assert wr == 0.5


class TestAllocationFloor:
    def test_allocation_floor_of_one_cent(self):
        # alloc_pct 0 -> spend is floored at 0.01: 0.01/0.52 -> 0.01 contracts
        bal, dd, wr, n = _run([_row(50.0, True, 0)], alloc_pct=0.0)
        assert bal == pytest.approx(0.2348, abs=1e-9)
        assert wr == 1.0
        assert n == 1


class TestMinLotFallback:
    def test_min_lot_fallback_with_out_of_band_price(self):
        # ask_c 150 is out-of-band (real prices are 0..100); with cost 1.45
        # and a 0.01 spend the computed lot is 0.0, so the min-lot fallback
        # buys 0.01 contracts. Dead code for ask_c in 0..100.
        bal, dd, wr, n = _run([_row(150.0, True, 0)], alloc_pct=0.01)
        assert n == 1
        assert wr == 1.0
        assert bal == pytest.approx(0.2255, abs=1e-9)
        assert dd == pytest.approx(0.019565, abs=1e-6)