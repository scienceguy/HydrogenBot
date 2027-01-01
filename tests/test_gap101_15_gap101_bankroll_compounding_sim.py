#!/usr/bin/env python3
"""Extended audit tests for scripts/bankroll_compounding_sim.py (GAP101-15).

The six symbols named in the dispatch (fee_per_contract, breakeven_win_rate,
band_lo, wilson_lower_bound, ledger_observations, planning_win_rates) are
already exercised end-to-end by tests/test_gap58_01_...py and
tests/test_gap64_24_...py. This file pins the edges and unguarded inputs those
tests leave open, plus main()'s ledger wiring (the one path no test reaches).

Pure/mocked fixtures only: synthetic JSONL ledgers in tmp_path, mocked
mc_stats/representative_path/REPO_ROOT for the main() tests. No network, keys,
services, or production source edits.

Pinned current behavior, including four unguarded paths reported here and not
fixed (each test says so in its name/comment):
  1. fee_per_contract goes negative for q > 1 (outside the model's domain, since
     the sim only generates q < 0.99 and entry = q + 0.01 <= 1.0).
  2. wilson_lower_bound raises ValueError when wins/n falls outside [0, 1]
     (negative wins or wins > n); planning_win_rates propagates it.
  3. ledger_observations skips a row whose entry_price is JSON null even when a
     usable price key is present (the .get default only applies when the key is
     absent), and counts a settlement row with null pnl as a LOSS (n increments,
     win False) rather than skipping it.
  4. planning_win_rates matches float band keys only: a JSON round-trip leaves
     string keys ("0.92"), which silently fall back to DEFAULT_WIN_RATES with
     n=0 and the measurements are lost. The results JSON writes string keys, so
     reloading it and re-planning would lose every measurement.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "bankroll_compounding_sim.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import bankroll_compounding_sim as bcs  # noqa: E402


def _write_jsonl(path: Path, records) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def _fake_stats(fraction, n_runs=2, **kwargs):
    """Minimal mc_stats-shaped result with every milestone hit."""
    return {
        "fraction": fraction,
        "n_runs": n_runs,
        "ruin_rate": 0.0,
        "n_ruined": 0,
        "n_stuck": 0,
        "median_trades_to_1M": 10.0,
        "max_drawdown": {
            "median": 0.01, "p90": 0.02, "p99": 0.03,
            "max_observed": 0.04, "p_gt_10pct": 0.0, "p_gt_30pct": 0.0,
            "p_gt_50pct": 0.0, "p_gt_80pct": 0.0,
        },
        "hit_stats": {
            m: {"n_hit": n_runs, "p_hit": 1.0, "trades_median": 5.0,
                "trades_p10": 1.0, "trades_p90": 9.0, "trades_max": 20.0}
            for m in bcs.MILESTONES
        },
    }


# --------------------------------------------------------------------------- fee


class TestFeePerContractEdges:
    def test_fee_negative_above_one_is_outside_the_model_domain(self):
        # q=1.01: the quadratic theta*q*(1-q) turns negative. The sim never
        # generates such a price (q < 0.99 and entry = q + SLIPPAGE <= 1.0),
        # so this pins the model's domain edge rather than a trade.
        assert bcs.fee_per_contract(1.01) == pytest.approx(
            bcs.FEE_THETA * 1.01 * (1.0 - 1.01)
        )
        assert bcs.fee_per_contract(1.01) < 0.0
        assert bcs.fee_per_contract(1.0) == 0.0

    def test_fee_at_every_band_lower_edge_uses_the_band_price(self):
        for lo, _hi in bcs.BANDS:
            assert bcs.fee_per_contract(lo) == pytest.approx(
                bcs.FEE_THETA * lo * (1.0 - lo)
            )
        # fee is symmetric around 0.5, so 0.92 and 0.08 match; bands differ
        assert bcs.fee_per_contract(0.92) == pytest.approx(bcs.fee_per_contract(0.08))
        assert bcs.fee_per_contract(0.92) != pytest.approx(bcs.fee_per_contract(0.95))


# ---------------------------------------------------------------- breakeven rate


class TestBreakevenWinRateEdges:
    def test_breakeven_92c_exact_value(self):
        # entry 0.93, fee 0.095*0.93*0.07
        assert bcs.breakeven_win_rate(0.92) == pytest.approx(0.9361845)

    def test_breakeven_above_99c_exceeds_one_and_is_unreachable(self):
        # ask 0.995 -> entry 1.005, fee > 0 -> breakeven > 1: no win rate can
        # break even, so the sim must never book a trade above 0.99.
        be = bcs.breakeven_win_rate(0.995)
        assert be == pytest.approx(1.004522625)
        assert be > 1.0
        assert bcs.breakeven_win_rate(0.99) == pytest.approx(1.0)

    def test_breakeven_is_strictly_increasing_in_ask(self):
        asks = [0.50, 0.80, 0.90, 0.92, 0.95, 0.97, 0.99]
        values = [bcs.breakeven_win_rate(a) for a in asks]
        assert all(b > a for a, b in zip(asks, asks[1:]))
        assert all(v > a for a, v in zip(asks, values))


# -------------------------------------------------------------------- band_lo


class TestBandLoEdges:
    def test_band_lo_nan_falls_through_to_the_last_band_lo(self):
        # NaN compares false against every hi, so the loop falls out and returns
        # BANDS[-1][0]. A malformed ledger price silently maps to the top band.
        assert bcs.band_lo(float("nan")) == bcs.BANDS[-1][0]
        assert bcs.band_lo(float("inf")) == bcs.BANDS[-1][0]

    def test_band_lo_nan_falls_through_to_the_last_band_lo(self):
        # NaN compares false against every hi, so the loop falls out and returns
        # BANDS[-1][0]. A malformed ledger price silently maps to the top band.
        assert bcs.band_lo(float("nan")) == bcs.BANDS[-1][0]
        assert bcs.band_lo(float("inf")) == bcs.BANDS[-1][0]


# --------------------------------------------------------------- wilson bounds


class TestWilsonLowerBoundEdges:
    def test_wilson_negative_n_returns_zero_via_the_guard(self):
        assert bcs.wilson_lower_bound(0, 0) == 0.0
        assert bcs.wilson_lower_bound(5, 0) == 0.0
        assert bcs.wilson_lower_bound(5, -5) == 0.0

    def test_wilson_out_of_range_wins_raises_value_error_current_behavior(self):
        # wins < 0 (or wins > n) makes p_hat fall outside [0, 1] and the variance
        # term negative -> math domain error. planning_win_rates propagates it.
        # Reported, not fixed: a ledger with a bad count should be skipped, not crash.
        with pytest.raises(ValueError):
            bcs.wilson_lower_bound(-1, 10)
        with pytest.raises(ValueError):
            bcs.wilson_lower_bound(11, 10)

    def test_wilson_all_wins_large_n_is_just_below_one(self):
        lcb = bcs.wilson_lower_bound(1000, 1000)
        assert 0.998 < lcb < 1.0

    def test_wilson_monotone_in_wins_for_fixed_n(self):
        values = [bcs.wilson_lower_bound(w, 50) for w in range(51)]
        assert all(b >= a for a, b in zip(values, values[1:]))
        assert values[0] == 0.0
        assert values[-1] == pytest.approx(bcs.wilson_lower_bound(50, 50))


# ---------------------------------------------------------- ledger_observations


class TestLedgerQuirksAndAggregation:
    def test_ledger_null_entry_price_with_price_present_skips_the_whole_row(
        self, tmp_path
    ):
        # row.get("entry_price", row.get("price")) returns the None value when the
        # key exists, so the fallback price is NOT used: the row is dropped,
        # including its count. Quirk pinned, not fixed.
        path = _write_jsonl(
            tmp_path / "x.jsonl",
            [{"entry_price": None, "price": 0.93, "outcome": 1.0, "side": "yes"}],
        )
        assert bcs.ledger_observations([str(path)])[0.92] == [0, 0]

    def test_ledger_settlement_null_pnl_counts_as_a_loss_not_skipped(self, tmp_path):
        # calibration null outcomes are skipped, but a settlement row with null
        # pnl becomes float(None or 0.0) > 0 == False and still increments n.
        path = _write_jsonl(
            tmp_path / "x.jsonl",
            [
                {"event": "settlement", "entry_price": 0.95, "pnl": None},
                {"event": "settlement", "entry_price": 0.95, "pnl": 0.0},
                {"event": "settlement", "entry_price": 0.95, "pnl": 0.5},
            ],
        )
        assert bcs.ledger_observations([str(path)])[0.95] == [1, 3]

    def test_ledger_row_with_both_outcome_and_event_uses_the_outcome_branch(
        self, tmp_path
    ):
        # "outcome" in row wins, so a settlement pnl is ignored when outcome exists.
        path = _write_jsonl(
            tmp_path / "x.jsonl",
            [{"entry_price": 0.93, "outcome": 1.0, "side": "yes",
              "event": "settlement", "pnl": -5.0}],
        )
        assert bcs.ledger_observations([str(path)])[0.92] == [1, 1]

    def test_ledger_row_with_neither_outcome_nor_event_is_skipped(self, tmp_path):
        path = _write_jsonl(
            tmp_path / "x.jsonl",
            [{"entry_price": 0.93, "note": "not an outcome"},
             {"event": "open", "entry_price": 0.93}],
        )
        assert bcs.ledger_observations([str(path)])[0.92] == [0, 0]

    def test_ledger_aggregates_multiple_files_and_ignores_missing_ones(self, tmp_path):
        a = _write_jsonl(tmp_path / "a.jsonl", [
            {"event": "settlement", "entry_price": 0.93, "pnl": 1.0},
            {"event": "settlement", "entry_price": 0.93, "pnl": -1.0},
        ])
        b = _write_jsonl(tmp_path / "b.jsonl", [
            {"event": "settlement", "entry_price": 0.96, "pnl": 1.0},
        ])
        obs = bcs.ledger_observations([str(a), str(b), str(tmp_path / "absent.jsonl")])
        assert obs[0.92] == [1, 2]
        assert obs[0.95] == [1, 1]
        assert obs[0.97] == [0, 0]

    def test_ledger_directory_path_is_ignored(self, tmp_path):
        # open() on a directory raises IsADirectoryError (an OSError) -> skipped
        assert bcs.ledger_observations([str(tmp_path)])[0.92] == [0, 0]

    def test_ledger_crlf_file_parses(self, tmp_path):
        path = tmp_path / "crlf.jsonl"
        path.write_bytes(
            b'{"event":"settlement","entry_price":0.95,"pnl":1.0}\r\n'
            b'{"event":"settlement","entry_price":0.95,"pnl":-1.0}\r\n'
        )
        assert bcs.ledger_observations([str(path)])[0.95] == [1, 2]


# ----------------------------------------------------------- planning_win_rates


class TestPlanningWinRateEdges:
    def test_planning_accepts_tuple_observations(self):
        rates = bcs.planning_win_rates({0.92: (95, 100)})
        p, n = rates[0.92]
        assert n == 100
        assert p == pytest.approx(bcs.wilson_lower_bound(95, 100))

    def test_planning_string_band_keys_silently_fall_back_to_defaults(self):
        # The results JSON writes string keys ("0.92"); reloading it and passing
        # it back would silently use DEFAULT_WIN_RATES with n=0 and lose the
        # measurements. Pinned as the current (silent) behavior.
        rates = bcs.planning_win_rates({"0.92": [95, 100]})
        assert rates == {lo: bcs.DEFAULT_WIN_RATES[lo] for lo, _ in bcs.BANDS}

    def test_planning_propagates_out_of_range_wins_value_error(self):
        # n >= MIN_OBS_LCB so the LCB branch runs and the bad count propagates
        with pytest.raises(ValueError):
            bcs.planning_win_rates({0.92: [-1, 30]})

    def test_planning_uses_lcb_at_exactly_min_obs_with_w_below_n(self):
        rates = bcs.planning_win_rates({0.92: [29, 30]})
        p, n = rates[0.92]
        assert n == bcs.MIN_OBS_LCB
        assert p == pytest.approx(bcs.wilson_lower_bound(29, 30))
        assert p < 29 / 30
        # a missing band still defaults while a measured one uses the LCB
        assert rates[0.95] == bcs.DEFAULT_WIN_RATES[0.95]


# ---------------------------------------------------------------- main ledger wiring


class TestMainLedgerWiring:
    def _run_main(self, monkeypatch, tmp_path, argv):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        monkeypatch.setattr(bcs, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(bcs, "mc_stats", lambda *a, **k: _fake_stats(a[0]))
        monkeypatch.setattr(
            bcs, "representative_path", lambda *a, **k: ([], 0, bcs.START, 0.0)
        )
        monkeypatch.setattr(sys, "argv", ["bankroll_compounding_sim.py", *argv])
        bcs.main()
        return json.loads((scripts / "bankroll_compounding_results.json").read_text())

    def test_main_with_ledger_file_uses_measured_lcb_and_writes_results(
        self, monkeypatch, tmp_path, capsys
    ):
        ledger = _write_jsonl(tmp_path / "paper.jsonl", [
            {"event": "settlement", "entry_price": 0.93, "pnl": 1.0} for _ in range(40)
        ] + [
            {"event": "settlement", "entry_price": 0.93, "pnl": -1.0} for _ in range(10)
        ] + [
            {"event": "settlement", "entry_price": 0.96, "pnl": 1.0} for _ in range(3)
        ] + [
            {"event": "settlement", "entry_price": 0.96, "pnl": -1.0},
        ])
        out = self._run_main(
            monkeypatch, tmp_path,
            ["--ledger", str(ledger), "--runs", "3", "--seed", "7"],
        )
        assert out["measured_observations"]["0.92"] == [40, 50]
        assert out["measured_observations"]["0.95"] == [3, 4]
        assert out["measured_observations"]["0.97"] == [0, 0]
        # n=50 >= 30 -> Wilson LCB, not the 0.94 assumption
        assert out["planning_win_rates"]["0.92"][0] == pytest.approx(
            bcs.wilson_lower_bound(40, 50)
        )
        assert out["planning_win_rates"]["0.92"][0] < 0.94
        assert out["planning_win_rates"]["0.92"][1] == 50
        # n=4 < 30 -> documented assumption, not the LCB
        assert out["planning_win_rates"]["0.95"] == list(bcs.DEFAULT_WIN_RATES[0.95])
        stdout = capsys.readouterr().out
        assert "measured LCB" in stdout
        assert str(ledger) in stdout  # the ledger list is printed
        assert "Raw results written" in stdout

    def test_main_ledger_flag_without_paths_uses_default_ledgers_and_zero_observations(
        self, monkeypatch, tmp_path, capsys
    ):
        # --ledger with no paths falls back to DEFAULT_LEDGERS; pointing those at
        # missing files keeps this deterministic and pins the distinction from
        # omitting the flag (measured_observations None vs a zeros dict).
        missing = [tmp_path / "nope1.jsonl", tmp_path / "nope2.jsonl"]
        monkeypatch.setattr(bcs, "DEFAULT_LEDGERS", missing)
        out = self._run_main(
            monkeypatch, tmp_path, ["--ledger", "--runs", "2", "--seed", "1"]
        )
        assert out["measured_observations"] == {
            "0.92": [0, 0], "0.95": [0, 0], "0.97": [0, 0],
        }
        assert out["planning_win_rates"] == {
            "0.92": list(bcs.DEFAULT_WIN_RATES[0.92]),
            "0.95": list(bcs.DEFAULT_WIN_RATES[0.95]),
            "0.97": list(bcs.DEFAULT_WIN_RATES[0.97]),
        }
        stdout = capsys.readouterr().out
        # the default ledger LIST is passed to the table, so it prints the paths
        # even though every file is missing - a cosmetic quirk, pinned as-is
        assert "Ledger observations from:" in stdout
        for p in missing:
            assert str(p) in stdout