#!/usr/bin/env python3
"""GAP63-12: Unit tests for tools/edge_floor_sweep.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(floor_to_lot, cluster_premium, sizing_grid_stats, row_open_epoch) plus
supporting symbols (load_rows, stats, percentile, momentum_threshold,
edge_floor_c, admit_row, knobs_stats, pass_all, sweep, grid, summarize,
_settle_epoch, _sized_row, _rank_key) and module constants
(DEFAULT_TAPE, DEFAULT_THRESHOLDS, DEFAULT_BANKROLL, DEFAULT_DD_PCT,
DEFAULT_KNOBS, DEPTH_KEYS, STAGE1_CUSHION, STAGE1_DEPTH, STAGE1_MOMENTUM,
STAGE2_EDGE, STAGE2_EV_PCT, STAGE2_TAKER, SIZING_FRACTIONS,
SIZING_BANKROLLS).

fees.py is imported at module level; mocked via sys.modules before import.
"""

import datetime
import json
import math
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

# --- Mock fees.py imported at module level ---
fees_mock = MagicMock()
fees_mock.buy_cash_out = lambda contracts, price, taker=False, series=None: (
    contracts * price)
fees_mock.taker_fee_cents = lambda contracts, price: contracts * price * 1.0
sys.modules["fees"] = fees_mock

sys.path.insert(0, "/opt/HydrogenBot/tools")

import edge_floor_sweep as efs  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_default_tape(self):
        assert efs.DEFAULT_TAPE == "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"

    def test_default_thresholds(self):
        assert efs.DEFAULT_THRESHOLDS == [0.0, 1.0, 1.5, 2.0, 2.5, 3.0]

    def test_default_bankroll(self):
        assert efs.DEFAULT_BANKROLL == 12.55

    def test_default_dd_pct(self):
        assert efs.DEFAULT_DD_PCT == 0.04

    def test_default_knobs(self):
        assert efs.DEFAULT_KNOBS == {
            "gates_min_cushion_z": 0.0,
            "min_depth_contracts": 10.0,
            "momentum_field": None,
            "momentum_pct": None,
            "model_min_edge_cents": 1.25,
            "min_ev_edge_pct": 0.0125,
            "taker_min_net_edge_cents": 1.00,
        }

    def test_depth_keys(self):
        assert efs.DEPTH_KEYS == ("depth_contracts", "depth", "depth_at_price")

    def test_stage1_cushion(self):
        assert efs.STAGE1_CUSHION == [0.0, 0.40, 0.55, 0.70, 0.85, 1.00, 1.35]

    def test_stage1_depth(self):
        assert efs.STAGE1_DEPTH == [10, 15, 20, 25, 40, 50]

    def test_stage1_momentum(self):
        assert efs.STAGE1_MOMENTUM == [0.0, 0.10, 0.25, 0.50, 0.75, 0.90]

    def test_stage2_edge(self):
        assert efs.STAGE2_EDGE == [1.00, 1.25, 1.50, 1.75, 2.00, 2.50]

    def test_stage2_ev_pct(self):
        assert efs.STAGE2_EV_PCT == [0.010, 0.015, 0.020, 0.025, 0.035]

    def test_stage2_taker(self):
        assert efs.STAGE2_TAKER == [0.85, 1.00, 1.25, 1.50]

    def test_sizing_fractions(self):
        assert efs.SIZING_FRACTIONS == [0.0005, 0.001, 0.002, 0.0025, 0.005,
                                        0.01, 0.02, 0.05, 0.50]

    def test_sizing_bankrolls(self):
        assert efs.SIZING_BANKROLLS == [10.34, 12.55, 12.96, 250.0]


# =====================================================================
# load_rows (supporting)
# =====================================================================

class TestLoadRows:
    def test_basic(self, tmp_path):
        p = tmp_path / "tape.jsonl"
        p.write_text(
            '{"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0}\n'
            '{"net_ev": 0.01, "q": 0.8}\n'
            'not json\n'
            '{"q": 0.9}\n'  # missing net_ev -> skipped
        )
        rows = efs.load_rows(str(p))
        assert len(rows) == 2

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert efs.load_rows(str(p)) == []

    def test_blank_lines_skipped(self, tmp_path):
        p = tmp_path / "tape.jsonl"
        p.write_text("\n\n")
        assert efs.load_rows(str(p)) == []


# =====================================================================
# stats (supporting)
# =====================================================================

class TestStats:
    def test_basic(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0},
            {"net_ev": 0.01, "q": 0.8, "entry_price_cents": 70.0,
             "breakeven_q": 0.7, "fee": 0.0},
        ]
        s = efs.stats(rows, threshold_c=1.0, contracts=1.0)
        assert s["threshold_c"] == 1.0
        assert s["admitted"] == 2
        assert s["net_pnl"] == 0.03  # 0.02 + 0.01
        assert s["model_wr"] == 0.75  # (0.7 + 0.8) / 2

    def test_empty(self):
        s = efs.stats([], threshold_c=1.0, contracts=1.0)
        assert s["admitted"] == 0
        assert s["net_pnl"] == 0.0
        assert s["sharpe"] is None
        assert "calmar" not in s  # calmar key absent when no admitted rows

    def test_threshold_filters(self):
        rows = [
            {"net_ev": 0.015, "q": 0.7, "entry_price_cents": 60.0},  # 1.5c edge
            {"net_ev": 0.005, "q": 0.7, "entry_price_cents": 60.0},  # 0.5c edge
        ]
        s = efs.stats(rows, threshold_c=1.0, contracts=1.0)
        assert s["admitted"] == 1  # only first row clears 1.0c floor

    def test_all_lose_pnl(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0},
        ]
        s = efs.stats(rows, threshold_c=0.0, contracts=1.0)
        # all_lose = -(60/100 + 0) = -0.60
        assert s["all_lose_pnl"] == -0.60

    def test_sharpe_none_single(self):
        rows = [{"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0}]
        s = efs.stats(rows, threshold_c=0.0, contracts=1.0)
        assert s["sharpe"] is None  # single element -> var=0


# =====================================================================
# percentile (supporting)
# =====================================================================

class TestPercentile:
    def test_basic(self):
        assert efs.percentile([1, 2, 3, 4, 5], 0.5) == 3.0

    def test_empty(self):
        assert efs.percentile([], 0.5) is None

    def test_single(self):
        assert efs.percentile([42.0], 0.5) == 42.0

    def test_interpolation(self):
        # pct=0.5 on [1,3] -> i=(2-1)*0.5=0.5 -> lo=0, interp: 1 + (3-1)*0.5 = 2
        assert efs.percentile([1.0, 3.0], 0.5) == 2.0

    def test_pct_one(self):
        assert efs.percentile([1, 2, 3], 1.0) == 3


# =====================================================================
# momentum_threshold (supporting)
# =====================================================================

class TestMomentumThreshold:
    def test_basic(self):
        rows = [
            {"momentum_velocity_1m": 1.0},
            {"momentum_velocity_1m": -2.0},
            {"momentum_velocity_1m": 3.0},
        ]
        thr = efs.momentum_threshold(rows, "momentum_velocity_1m", 0.5)
        # abs values: [1, 2, 3] -> median = 2.0
        assert thr == 2.0

    def test_missing_field_skipped(self):
        rows = [
            {"momentum_velocity_1m": 1.0},
            {"other": 5.0},
        ]
        thr = efs.momentum_threshold(rows, "momentum_velocity_1m", 0.5)
        assert thr == 1.0


# =====================================================================
# edge_floor_c (supporting)
# =====================================================================

class TestEdgeFloorC:
    def test_model_edge_binds(self):
        knobs = {"model_min_edge_cents": 2.0, "min_ev_edge_pct": 0.01}
        # min_ev_edge_pct * 100 = 1.0 -> max(2.0, 1.0) = 2.0
        assert efs.edge_floor_c(knobs) == 2.0

    def test_ev_pct_binds(self):
        knobs = {"model_min_edge_cents": 1.0, "min_ev_edge_pct": 0.03}
        # min_ev_edge_pct * 100 = 3.0 -> max(1.0, 3.0) = 3.0
        assert efs.edge_floor_c(knobs) == 3.0

    def test_equal(self):
        knobs = {"model_min_edge_cents": 1.25, "min_ev_edge_pct": 0.0125}
        assert efs.edge_floor_c(knobs) == 1.25


# =====================================================================
# admit_row (supporting)
# =====================================================================

class TestAdmitRow:
    def test_admitted(self):
        row = {"net_ev": 0.02, "q": 0.7}  # 2.0c edge >= floor 1.25c
        knobs = dict(efs.DEFAULT_KNOBS)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is True
        assert reason == "admitted"

    def test_edge_below_floor(self):
        row = {"net_ev": 0.01}  # 1.0c edge < floor 1.25c
        knobs = dict(efs.DEFAULT_KNOBS)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is False
        assert "net_ev" in reason

    def test_cushion_z_blocks(self):
        row = {"net_ev": 0.02, "cushion_z": 0.3}
        knobs = dict(efs.DEFAULT_KNOBS, gates_min_cushion_z=0.5)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is False
        assert "cushion_z" in reason

    def test_depth_blocks(self):
        row = {"net_ev": 0.02, "depth_contracts": 5.0}
        knobs = dict(efs.DEFAULT_KNOBS, min_depth_contracts=10.0)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is False
        assert "depth" in reason

    def test_no_depth_column_unmeasurable(self):
        row = {"net_ev": 0.02}  # no depth column at all
        knobs = dict(efs.DEFAULT_KNOBS, min_depth_contracts=10.0)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is True  # depth gate unmeasurable -> not blocked


# =====================================================================
# knobs_stats (supporting)
# =====================================================================

class TestKnobsStats:
    def test_basic(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0},
        ] * 25  # 25 rows to pass n>=20
        knobs = dict(efs.DEFAULT_KNOBS)
        out = efs.knobs_stats(rows, knobs, contracts=1.0)
        assert out["admitted"] == 25
        assert out["net_pnl"] == pytest.approx(0.5)  # 25 * 0.02
        assert "constraints" in out

    def test_no_admitted(self):
        rows = [
            {"net_ev": 0.001, "q": 0.7, "entry_price_cents": 60.0},
        ]  # 0.1c edge < floor 1.25c
        knobs = dict(efs.DEFAULT_KNOBS)
        out = efs.knobs_stats(rows, knobs, contracts=1.0)
        assert out["admitted"] == 0
        assert out["score"] is None

    def test_constraints_shape(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0},
        ] * 25
        knobs = dict(efs.DEFAULT_KNOBS)
        out = efs.knobs_stats(rows, knobs, contracts=1.0)
        c = out["constraints"]
        assert "n_admitted_ge_20" in c
        assert "pnl_positive" in c
        assert "dd_le_4pct" in c
        assert "no_negative_ev_row" in c


# =====================================================================
# pass_all (supporting)
# =====================================================================

class TestPassAll:
    def test_all_true(self):
        stats_row = {"constraints": {
            "n_admitted_ge_20": True,
            "pnl_positive": True,
            "dd_le_4pct": True,
            "no_negative_ev_row": True,
        }}
        assert efs.pass_all(stats_row) is True

    def test_one_false(self):
        stats_row = {"constraints": {
            "n_admitted_ge_20": True,
            "pnl_positive": True,
            "dd_le_4pct": True,
            "no_negative_ev_row": False,
        }}
        assert efs.pass_all(stats_row) is False


# =====================================================================
# sweep / grid / summarize (supporting)
# =====================================================================

class TestSweepGridSummarize:
    def test_grid(self):
        base = {"a": 1}
        result = efs.grid(rows=[], base=base, x=[1, 2], y=["a", "b"])
        assert len(result) == 4
        keysets = {tuple(sorted(d.keys())) for d in result}
        assert keysets == {("a", "x", "y")}

    def test_sweep(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0},
        ] * 25
        base = [dict(efs.DEFAULT_KNOBS)]
        cands = efs.sweep(rows, base, contracts=1.0)
        assert len(cands) == 1
        assert cands[0]["admitted"] == 25

    def test_summarize(self):
        cands = [
            {"score": 0.5, "admitted": 25, "net_pnl": 0.5,
             "all_lose_pnl": -1.0, "max_dd": 0.1, "calmar": 5.0,
             "calmar_bound": 0.5, "min_edge_c": 1.5,
             "constraints": {"n_admitted_ge_20": True, "pnl_positive": True,
                             "dd_le_4pct": True, "no_negative_ev_row": True},
             "knobs": {"a": 1}},
        ]
        out = efs.summarize(cands, limit=1)
        assert len(out) == 1
        assert out[0]["score"] == 0.5
        assert out[0]["admitted"] == 25


# =====================================================================
# floor_to_lot (named target)
# =====================================================================

class TestFloorToLot:
    def test_basic(self):
        assert efs.floor_to_lot(1.234) == 1.23

    def test_exact(self):
        assert efs.floor_to_lot(1.25) == 1.25

    def test_rounds_down(self):
        assert efs.floor_to_lot(1.259) == 1.25

    def test_zero(self):
        assert efs.floor_to_lot(0.0) == 0.0

    def test_negative(self):
        # math.floor(-0.5*100)/100 = -50/100 = -0.5
        assert efs.floor_to_lot(-0.5) == -0.5

    def test_small(self):
        assert efs.floor_to_lot(0.005) == 0.0  # floor(0.5)/100 = 0.0


# =====================================================================
# cluster_premium (named target)
# =====================================================================

class TestClusterPremium:
    def test_basic(self):
        events = [
            (100.0, 200.0, 10.0),   # open 100, settle 200, premium 10
            (150.0, 250.0, 5.0),    # overlaps first
        ]
        # At ts=100: +10 -> open=10; at ts=150: +5 -> open=15 peak;
        # at ts=200: -10 -> open=5; at ts=250: -5 -> open=0
        peak = efs.cluster_premium(events)
        assert peak == 15.0

    def test_no_overlap(self):
        events = [
            (100.0, 200.0, 10.0),
            (200.0, 300.0, 5.0),   # settles exactly when first opens
        ]
        # sort key (ts, type): at ts=200, type 0 (settle) comes before type 1 (open)
        # so -10 then +5 -> open goes 10 -> 0 -> 5, peak 10
        peak = efs.cluster_premium(events)
        assert peak == 10.0

    def test_empty(self):
        assert efs.cluster_premium([]) == 0.0

    def test_none_settle_skipped(self):
        events = [
            (100.0, None, 10.0),   # no settle -> skipped entirely
        ]
        assert efs.cluster_premium(events) == 0.0


# =====================================================================
# sizing_grid_stats (named target)
# =====================================================================

class TestSizingGridStats:
    def test_no_admitted(self):
        rows = [
            {"net_ev": 0.001, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0},
        ]  # edge below floor
        knobs = dict(efs.DEFAULT_KNOBS)
        out = efs.sizing_grid_stats(rows, knobs, fraction=0.01, bankroll=12.55)
        assert out["admitted"] == 0
        assert out["traded"] == 0

    def test_basic(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0, "ts": "2026-01-01T00:00:00"},
        ] * 25
        knobs = dict(efs.DEFAULT_KNOBS)
        out = efs.sizing_grid_stats(rows, knobs, fraction=0.5, bankroll=12.55)
        assert out["admitted"] == 25
        assert out["traded"] > 0
        assert out["net_pnl"] > 0
        assert "premium_pct" in out
        assert "max_dd_ev_curve" in out

    def test_all_dropped_by_lot_floor(self):
        rows = [
            {"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
             "breakeven_q": 0.6, "fee": 0.0, "ts": "2026-01-01T00:00:00"},
        ] * 25
        knobs = dict(efs.DEFAULT_KNOBS)
        # tiny fraction -> cap rounds to 0 contracts
        out = efs.sizing_grid_stats(rows, knobs, fraction=0.0001, bankroll=12.55)
        assert out["traded"] == 0
        assert out["dropped_by_lot_floor"] == 25


# =====================================================================
# row_open_epoch (named target)
# =====================================================================

class TestRowOpenEpoch:
    def test_basic(self):
        row = {"ts": "2026-01-01T00:00:00"}
        epoch = efs.row_open_epoch(row)
        expected = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
        assert abs(epoch - expected) < 1.0

    def test_missing_ts(self):
        assert efs.row_open_epoch({}) == 0.0

    def test_invalid_ts(self):
        assert efs.row_open_epoch({"ts": "not-a-date"}) == 0.0

    def test_none_ts(self):
        assert efs.row_open_epoch({"ts": None}) == 0.0


# =====================================================================
# _settle_epoch / _sized_row / _rank_key (supporting)
# =====================================================================

class TestSettleEpoch:
    def test_basic(self):
        row = {"ts": "2026-01-01T00:00:00", "minutes_left": 15.0}
        result = efs._settle_epoch(row)
        assert result is not None
        # ts + 15 min = ts + 900s
        ts = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
        assert abs(result - (ts + 900.0)) < 1.0

    def test_no_minutes_left_defaults_15(self):
        row = {"ts": "2026-01-01T00:00:00"}
        result = efs._settle_epoch(row)
        assert result is not None

    def test_missing_ts(self):
        assert efs._settle_epoch({}) is None

    def test_invalid_ts(self):
        assert efs._settle_epoch({"ts": "bad"}) is None


class TestSizedRow:
    def test_basic(self):
        row = {"entry_price_cents": 60.0, "fee": 0.0}
        result = efs._sized_row(row, fraction=0.5, bankroll=12.55)
        assert result is not None
        contracts, cash = result
        assert contracts > 0
        assert cash > 0

    def test_zero_price(self):
        row = {"entry_price_cents": 0.0, "fee": 0.0}
        assert efs._sized_row(row, fraction=0.5, bankroll=12.55) is None

    def test_zero_cap(self):
        row = {"entry_price_cents": 60.0, "fee": 0.0}
        assert efs._sized_row(row, fraction=0.0, bankroll=12.55) is None


class TestRankKey:
    def test_basic(self):
        item = {"score": 0.5, "admitted": 25, "constraints": {
            "n_admitted_ge_20": True,
            "pnl_positive": True,
            "dd_le_4pct": True,
            "no_negative_ev_row": True,
        }}
        key = efs._rank_key(item)
        assert len(key) == 3
        # feasible -> first element 0
        assert key[0] == 0

    def test_infeasible(self):
        item = {"score": 0.5, "admitted": 25, "constraints": {
            "n_admitted_ge_20": False,
            "pnl_positive": True,
            "dd_le_4pct": True,
            "no_negative_ev_row": True,
        }}
        key = efs._rank_key(item)
        assert key[0] == 1  # infeasible
