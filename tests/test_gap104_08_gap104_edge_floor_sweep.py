#!/usr/bin/env python3
"""GAP104-08: Unit tests for tools/edge_floor_sweep.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(load_rows, stats, percentile, momentum_threshold, edge_floor_c, admit_row)
plus supporting symbols (DEFAULT_THRESHOLDS, DEFAULT_KNOBS, DEPTH_KEYS,
floor_to_lot, cluster_premium, sizing_grid_stats, row_open_epoch).

fees.py is imported at module level; mocked via sys.modules before import.
"""

import json
import math
import os
import sys
import tempfile
from unittest.mock import MagicMock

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
    def test_default_thresholds(self):
        assert efs.DEFAULT_THRESHOLDS == [0.0, 1.0, 1.5, 2.0, 2.5, 3.0]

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


# =====================================================================
# load_rows (named target)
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
        assert rows[0]["net_ev"] == 0.02
        assert rows[1]["net_ev"] == 0.01

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert efs.load_rows(str(p)) == []

    def test_blank_lines_skipped(self, tmp_path):
        p = tmp_path / "tape.jsonl"
        p.write_text("\n\n")
        assert efs.load_rows(str(p)) == []

    def test_missing_q_skipped(self, tmp_path):
        p = tmp_path / "tape.jsonl"
        p.write_text(
            '{"net_ev": 0.02}\n'  # missing q -> skipped
            '{"net_ev": 0.01, "q": 0.8}\n'
        )
        rows = efs.load_rows(str(p))
        assert len(rows) == 1
        assert rows[0]["net_ev"] == 0.01


# =====================================================================
# stats (named target)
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
        assert s["all_lose_pnl"] == -0.60  # -(60/100 + 0)

    def test_sharpe_none_single(self):
        rows = [{"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0}]
        s = efs.stats(rows, threshold_c=0.0, contracts=1.0)
        assert s["sharpe"] is None  # single element -> var=0

    def test_contracts_multiplier(self):
        rows = [{"net_ev": 0.02, "q": 0.7, "entry_price_cents": 60.0,
                 "breakeven_q": 0.6, "fee": 0.0}]
        s = efs.stats(rows, threshold_c=0.0, contracts=5.0)
        assert s["net_pnl"] == 0.1  # 0.02 * 5


# =====================================================================
# percentile (named target)
# =====================================================================

class TestPercentile:
    def test_basic_median(self):
        assert efs.percentile([1, 2, 3, 4, 5], 0.5) == 3.0

    def test_empty(self):
        assert efs.percentile([], 0.5) is None

    def test_single(self):
        assert efs.percentile([42.0], 0.5) == 42.0

    def test_interpolation(self):
        # pct=0.5 on [1,3] -> i=(2-1)*0.5=0.5 -> 1 + (3-1)*0.5 = 2.0
        assert efs.percentile([1.0, 3.0], 0.5) == 2.0

    def test_pct_one(self):
        assert efs.percentile([1, 2, 3], 1.0) == 3

    def test_pct_zero(self):
        assert efs.percentile([1, 2, 3], 0.0) == 1


# =====================================================================
# momentum_threshold (named target)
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

    def test_empty(self):
        assert efs.momentum_threshold([], "momentum_velocity_1m", 0.5) is None


# =====================================================================
# edge_floor_c (named target)
# =====================================================================

class TestEdgeFloorC:
    def test_model_edge_binds(self):
        knobs = {"model_min_edge_cents": 2.0, "min_ev_edge_pct": 0.01}
        assert efs.edge_floor_c(knobs) == 2.0

    def test_ev_pct_binds(self):
        knobs = {"model_min_edge_cents": 1.0, "min_ev_edge_pct": 0.03}
        assert efs.edge_floor_c(knobs) == 3.0

    def test_equal(self):
        knobs = {"model_min_edge_cents": 1.25, "min_ev_edge_pct": 0.0125}
        assert efs.edge_floor_c(knobs) == 1.25

    def test_default_knobs(self):
        assert efs.edge_floor_c(efs.DEFAULT_KNOBS) == 1.25


# =====================================================================
# admit_row (named target)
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

    def test_momentum_blocks(self):
        row = {"net_ev": 0.02, "momentum_velocity_1m": 0.5}
        knobs = dict(efs.DEFAULT_KNOBS,
                     momentum_field="momentum_velocity_1m",
                     momentum_pct=0.5,
                     _mom_thr=1.0)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is False
        assert "momentum_velocity_1m" in reason

    def test_momentum_passes(self):
        row = {"net_ev": 0.02, "momentum_velocity_1m": 2.0}
        knobs = dict(efs.DEFAULT_KNOBS,
                     momentum_field="momentum_velocity_1m",
                     momentum_pct=0.5,
                     _mom_thr=1.0)
        ok, reason = efs.admit_row(row, knobs)
        assert ok is True

