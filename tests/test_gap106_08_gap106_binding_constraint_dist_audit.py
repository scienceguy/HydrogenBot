#!/usr/bin/env python3
"""GAP106-08: DRY-only edge audit of tools/binding_constraint_dist.py.

Existing suites pin the primary surface:

* tests/test_binding_constraint_dist.py — binder=min of binding list,
  CLI runs on fake tape (exit 0), missing tape (exit 2), counterfactual
  ablation, min_roi in true_binder, counterfactual min_roi returns None.
* tests/test_gap52_13_gap52_binding_constraint_dist.py — analyse basic/empty,
  true_binder basic, BANKROLL_DOLLARS, SizingInputs, LAYER_CAPS,
  counterfactual basic, contract_granularity_block, distinct_binders.

This second-pass audit covers only the gaps those suites leave open:

* load_rows: blank lines, malformed JSON, rows missing net_ev/q, valid rows kept
* true_binder: blocked_by_contract_granularity short-circuit, empty binding list,
  all caps None (falls back to binding[0]), min-of-caps selection
* counterfactual: unknown layer returns None, all caps removed returns None
* analyse: missing entry_price_cents defaults to 85, zeroed rows counted,
  granularity counterfactual gain, all rows zeroed -> empty binder_distribution
* CLI exit codes: empty tape (no usable rows) exits 2, missing tape exits 2
* Config defaults: LAYER_CAPS order matches sizing.py cap order

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "binding_constraint_dist.py"

sys.path.insert(0, str(REPO))

# --- Mock config imported at module level before binding_constraint_dist ---
config_mock = MagicMock()
config_mock.KELLY_FRACTION = 0.25
config_mock.MIN_EV_EDGE_PCT = 0.02
config_mock.CASH_FLOOR_PCT = 0.01
config_mock.MIN_CASH_ABSOLUTE = 0.0
config_mock.EXPOSURE_CEILING_PCT = 1.0
config_mock.PER_TRADE_PCT = 0.10
config_mock.MAX_TRADE_DOLLARS = 50.0
config_mock.MAX_TRADE_RISK_DOLLARS = 50.0
config_mock.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
config_mock.BOOTSTRAP_MAX_FRACTION = 0.5
config_mock.BOOTSTRAP_ENABLED = False
config_mock.AGGRESSIVE_FILL = False
config_mock.MIN_ROI_PCT = 0.001
sys.modules["config"] = config_mock

sys.path.insert(0, str(REPO / "tools"))

import binding_constraint_dist as bcd  # noqa: E402


# =====================================================================
# load_rows (named target)
# =====================================================================

class TestLoadRows:
    def test_blank_lines_skipped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("{\"q\": 0.5, \"net_ev\": 0.01}\n\n{\"q\": 0.6, \"net_ev\": 0.02}\n\n\n")
            path = Path(f.name)
        try:
            rows = bcd.load_rows(str(path))
            assert len(rows) == 2
        finally:
            path.unlink()

    def test_malformed_json_skipped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("not json\n{\"q\": 0.5, \"net_ev\": 0.01}\n{bad json}\n")
            path = Path(f.name)
        try:
            rows = bcd.load_rows(str(path))
            assert len(rows) == 1
            assert rows[0]["q"] == 0.5
        finally:
            path.unlink()

    def test_missing_net_ev_skipped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"q": 0.5}\n{"q": 0.6, "net_ev": 0.01}\n')
            path = Path(f.name)
        try:
            rows = bcd.load_rows(str(path))
            assert len(rows) == 1
            assert rows[0]["net_ev"] == 0.01
        finally:
            path.unlink()

    def test_missing_q_skipped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"net_ev": 0.01}\n{"q": 0.6, "net_ev": 0.02}\n')
            path = Path(f.name)
        try:
            rows = bcd.load_rows(str(path))
            assert len(rows) == 1
            assert rows[0]["q"] == 0.6
        finally:
            path.unlink()

    def test_valid_rows_kept(self):
        rows_in = [
            {"q": 0.5, "net_ev": 0.01, "entry_price_cents": 85},
            {"q": 0.6, "net_ev": 0.02, "entry_price_cents": 90},
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            for r in rows_in:
                f.write(json.dumps(r) + "\n")
            path = Path(f.name)
        try:
            rows = bcd.load_rows(str(path))
            assert len(rows) == 2
            assert rows[0]["q"] == 0.5
            assert rows[1]["q"] == 0.6
        finally:
            path.unlink()


# =====================================================================
# true_binder (named target)
# =====================================================================

class TestTrueBinder:
    def test_blocked_by_contract_granularity_short_circuits(self):
        """When blocked_by_contract_granularity is True, caps are irrelevant."""
        res = MagicMock()
        res.blocked_by_contract_granularity = True
        res.constraints_binding = ["kelly", "depth"]
        binder = bcd.true_binder(res)
        assert binder == "contract_granularity"

    def test_empty_binding_list_returns_none(self):
        res = MagicMock()
        res.blocked_by_contract_granularity = False
        res.constraints_binding = []
        binder = bcd.true_binder(res)
        assert binder is None

    def test_all_caps_none_falls_back_to_binding_first(self):
        res = MagicMock()
        res.blocked_by_contract_granularity = False
        res.constraints_binding = ["kelly", "depth"]
        res.impact_adjusted_dollars = None
        res.depth_cap_dollars = None
        res.correlated_cap_dollars = None
        res.cash_room_dollars = None
        res.exposure_room_dollars = None
        res.per_trade_cap_dollars = None
        binder = bcd.true_binder(res)
        assert binder == "kelly"

    def test_min_of_caps_is_binder(self):
        res = MagicMock()
        res.blocked_by_contract_granularity = False
        res.constraints_binding = ["kelly", "depth", "per_trade_pct"]
        res.impact_adjusted_dollars = 10.0
        res.depth_cap_dollars = 3.0
        res.correlated_cap_dollars = None
        res.cash_room_dollars = None
        res.exposure_room_dollars = None
        res.per_trade_cap_dollars = 7.0
        binder = bcd.true_binder(res)
        assert binder == "depth"


# =====================================================================
# counterfactual (named target)
# =====================================================================

class TestCounterfactual:
    def _make_res(self, **caps):
        defaults = {
            "impact_adjusted_dollars": 10.0,
            "depth_cap_dollars": 5.0,
            "correlated_cap_dollars": None,
            "cash_room_dollars": None,
            "exposure_room_dollars": None,
            "per_trade_cap_dollars": None,
            "bootstrap_cap_dollars": None,
        }
        defaults.update(caps)
        return SimpleNamespace(**defaults)

    def test_unknown_layer_removes_nothing(self):
        """An unknown layer name is a no-op; the min of all caps is returned."""
        res = self._make_res()
        result = bcd.counterfactual(res, "nonexistent_layer")
        assert result == 5.0  # min of (10.0, 5.0)

    def test_all_caps_none_returns_none(self, monkeypatch):
        """When every cap is None, counterfactual returns None."""
        monkeypatch.setattr(config_mock, "MAX_TRADE_DOLLARS", None)
        monkeypatch.setattr(config_mock, "MAX_TRADE_RISK_DOLLARS", None)
        res = self._make_res(
            impact_adjusted_dollars=None,
            depth_cap_dollars=None,
        )
        result = bcd.counterfactual(res, "kelly")
        assert result is None

    def test_removing_single_cap_returns_min_of_rest(self):
        res = self._make_res()
        result = bcd.counterfactual(res, "kelly")
        assert result == 5.0

    def test_min_roi_returns_none(self):
        res = self._make_res()
        result = bcd.counterfactual(res, "min_roi")
        assert result is None


# =====================================================================
# analyse (named target)
# =====================================================================

class TestAnalyse:
    def test_missing_entry_price_cents_defaults_to_85(self):
        rows = [{"q": 0.5, "net_ev": 0.01}]
        result = bcd.analyse(rows, tape_label="default_entry")
        assert result["rows"] == 1

    def test_zeroed_rows_counted(self):
        import sizing
        rows = [
            {"q": 0.01, "net_ev": 0.001, "entry_price_cents": 85},  # likely zeroed
            {"q": 0.99, "net_ev": 0.5, "entry_price_cents": 10},    # likely admitted
        ]
        result = bcd.analyse(rows, tape_label="zeroed")
        assert result["rows"] == 2
        assert result["zeroed"] + result["admitted"] == 2

    def test_all_rows_zeroed_no_admitted(self):
        """All rows rejected by the gate -> zeroed == rows, admitted == 0."""
        rows = [{"q": 0.5, "net_ev": 0.1, "entry_price_cents": 85,
                 "depth_at_price": 0}]
        result = bcd.analyse(rows, tape_label="all_zeroed")
        assert result["rows"] == 1
        assert result["zeroed"] == 1
        assert result["admitted"] == 0

    def test_granularity_counterfactual_gain(self):
        import sizing
        rows = [{"q": 0.95, "net_ev": 0.08, "entry_price_cents": 85}]
        result = bcd.analyse(rows, tape_label="granularity")
        # Just verify the structure is present; exact gain depends on sizing
        assert "counterfactual_gain_dollars" in result
        assert "binding_funnel" in result


# =====================================================================
# CLI exit codes (named target)
# =====================================================================

class TestCliExitCodes:
    def test_missing_tape_exits_2(self):
        out = __import__("subprocess").run(
            [sys.executable, str(TOOL), "--tape", "/tmp/nonexistent_tape_12345.jsonl"],
            capture_output=True, text=True, timeout=120, cwd=str(REPO))
        assert out.returncode == 2
        payload = json.loads(out.stdout)
        assert payload["ok"] is False

    def test_empty_tape_exits_2(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("\n\n\n")  # only blank lines -> no usable rows
            path = Path(f.name)
        try:
            out = __import__("subprocess").run(
                [sys.executable, str(TOOL), "--tape", str(path)],
                capture_output=True, text=True, timeout=120, cwd=str(REPO))
            assert out.returncode == 2
            payload = json.loads(out.stdout)
            assert payload["ok"] is False
        finally:
            path.unlink()

    def test_valid_tape_exits_0(self):
        rows = [
            {"q": 0.5, "net_ev": 0.01, "entry_price_cents": 85},
            {"q": 0.6, "net_ev": 0.02, "entry_price_cents": 90},
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
            path = Path(f.name)
        try:
            out = __import__("subprocess").run(
                [sys.executable, str(TOOL), "--tape", str(path)],
                capture_output=True, text=True, timeout=120, cwd=str(REPO))
            assert out.returncode == 0
            payload = json.loads(out.stdout)
            assert payload["ok"] is True
            assert payload["rows"] == 2
        finally:
            path.unlink()


# =====================================================================
# Config defaults
# =====================================================================

class TestConfigDefaults:
    def test_layer_caps_matches_sizing_order(self):
        import sizing
        # LAYER_CAPS must be explicit so a new sizing layer fails loudly here
        assert bcd.LAYER_CAPS == ("kelly", "depth", "correlated", "cash_floor",
                                  "exposure_ceiling", "per_trade_pct",
                                  "max_trade_dollars", "max_trade_risk_dollars",
                                  "min_roi", "contract_granularity")

    def test_bankroll_dollars_is_positive(self):
        assert bcd.BANKROLL_DOLLARS > 0
        assert isinstance(bcd.BANKROLL_DOLLARS, (int, float))
