#!/usr/bin/env python3
"""GAP62-08: scripts/sweep_significance.py - window-clustered significance test.

The script is a single main() with module-level constants (PARQUET, OUT,
CONFIG, N_BOOT, RNG), so tests drive it with a synthetic parquet: the fixture
helper patches those four attributes (monkeypatch, restored per test) and calls
main(), then reads the JSON it writes. No live network/keys/services; DRY-only.

Pinned behaviour (all measured, not assumed):
  * one entry per market (first ROW THAT PASSES THE GATES, keep="first");
  * gates are inclusive: price in [0.75, 0.85], z >= 1.25, tte >= 120
    (tte = secs_to_expiry clipped up to 1.0);
  * per-market vol needs >= 4 rows (else NaN -> z NaN -> no candidate);
  * zero vol with a non-zero spot/strike ratio gives z = +inf and PASSES
    (division by 0, no guard);
  * ZERO candidates (or an empty parquet) raises ValueError inside the
    bootstrap (np.concatenate([])), it does not write a zero/NEGATIVE result;
  * missing parquet raises FileNotFoundError;
  * binomial z = (wins - sum(price)) / sqrt(sum(p*(1-p))), two-sided p via erf;
  * verdict: SIGNIFICANT-POSITIVE iff CI low > 0 and p < 0.05; else
    POSITIVE-NOT-SIGNIFICANT if mean_pnl > 0; else NEGATIVE;
  * the input parquet is not modified; the output JSON matches stdout.

DRY only: writes only under tmp_path via monkeypatched PARQUET/OUT.
"""
from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/sweep_significance.py")
_spec = importlib.util.spec_from_file_location("_gap62_08_sweep", TOOL_PATH)
s = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s)  # __name__ != "__main__": no side effects

COLS = ["market_id", "timestamp_ms", "spot_price", "strike_price",
        "secs_to_expiry", "yes_bid_p1", "outcome"]


def _vol(spots, ts):
    """Independent copy of the script's per-market vol estimator."""
    lr = np.diff(np.log(np.maximum(np.asarray(spots, float), 1e-9)))
    dt = np.maximum(np.diff(np.asarray(ts, float)) / 1000.0, 0.05)
    return float(np.sqrt(np.mean(lr ** 2 / dt)))


def _market(market, prices, outcomes, tte=500.0, z=5.0, drift=0.001, ts0=0):
    """6+ rows per market, constant drift so vol == drift, strike chosen for a
    target z (vol and dt are recomputed here, independently of the script)."""
    n = len(prices)
    assert len(outcomes) == n
    spots = [100.0 * np.exp(drift * k) for k in range(n)]
    ts = [ts0 + k * 1000 for k in range(n)]
    vol = _vol(spots, ts)
    rows = []
    for k in range(n):
        strike = spots[k] * np.exp(-z * vol * np.sqrt(tte)) if vol > 0 else spots[k]
        rows.append((market, ts[k], round(spots[k], 6), round(strike, 6),
                     tte, prices[k], outcomes[k]))
    return rows


def _flat(market, n=6, price=0.80, outcome=1, strike=99.0, tte=500.0):
    """Flat spot (vol == 0) with a real gap to strike -> z = +inf."""
    return [(market, k * 1000, 100.0, strike, tte, price, outcome) for k in range(n)]


@pytest.fixture
def run(tmp_path, monkeypatch):
    def _run(rows, n_boot=200, seed=5):
        pq = tmp_path / "in.parquet"
        out = tmp_path / "out.json"
        pd.DataFrame(rows, columns=COLS).to_parquet(pq)
        monkeypatch.setattr(s, "PARQUET", str(pq))
        monkeypatch.setattr(s, "OUT", str(out))
        monkeypatch.setattr(s, "N_BOOT", n_boot)
        monkeypatch.setattr(s, "RNG", np.random.default_rng(seed))
        assert s.main() == 0
        return json.loads(out.read_text())
    return _run


def _binomial(wins, prices):
    p = np.asarray(prices, float)
    expected = float(p.sum())
    var = float((p * (1 - p)).sum())
    z = (wins - expected) / math.sqrt(var) if var > 0 else 0.0
    p_two = 2 * (1 - 0.5 * (1 + math.erf(abs(z) / math.sqrt(2))))
    return expected, z, p_two


# ---------------------------------------------------------------------------
# happy path and the written output contract
# ---------------------------------------------------------------------------
def test_happy_path_single_trade(run):
    o = run(_market("m1", [0.80] * 6, [1] * 6))
    assert o["n_trades"] == 1
    assert o["n_distinct_markets"] == 1
    assert o["wins"] == 1
    assert o["win_rate"] == 1.0
    assert o["expected_wins_if_fair"] == 0.8
    assert o["mean_pnl_cents"] == 20.0
    assert o["boot_mean_pnl_ci95"] == [20.0, 20.0]
    assert o["boot_total_return_ci95"] == [0.0375, 0.0375]
    assert o["edge_z_vs_fair_price"] == 0.5
    assert o["p_value_two_sided"] == 0.6171
    assert o["verdict"] == "POSITIVE-NOT-SIGNIFICANT"
    assert o["config"]["min_z"] == 1.25
    assert list(o["config"]["band"]) == [0.75, 0.85]
    assert o["caveat"].startswith("fill-at-touch assumption")


def test_output_contract_keys_and_stdout_json(run, capsys):
    o = run(_market("m1", [0.80] * 6, [1] * 6))
    required = {"config", "n_trades", "n_distinct_markets", "wins", "win_rate",
                "expected_wins_if_fair", "mean_pnl_cents", "boot_mean_pnl_ci95",
                "boot_total_return_ci95", "edge_z_vs_fair_price",
                "p_value_two_sided", "verdict", "caveat"}
    assert required <= set(o)
    assert o["n_distinct_markets"] == o["n_trades"]  # one entry per market
    lo_m, hi_m = o["boot_mean_pnl_ci95"]
    lo_r, hi_r = o["boot_total_return_ci95"]
    assert lo_m <= hi_m and lo_r <= hi_r
    assert all(math.isfinite(v) for v in (lo_m, hi_m, lo_r, hi_r))
    # stdout is the same JSON document
    assert json.loads(capsys.readouterr().out) == o


# ---------------------------------------------------------------------------
# one entry per market: dedup keeps the first QUALIFYING row
# ---------------------------------------------------------------------------
def test_one_entry_per_market_two_markets(run):
    o = run(_market("m1", [0.80] * 6, [1] * 6) + _market("m2", [0.78] * 4, [0] * 4))
    assert o["n_trades"] == 2
    assert o["n_distinct_markets"] == 2
    assert o["wins"] == 1
    assert o["expected_wins_if_fair"] == 1.58
    assert o["mean_pnl_cents"] == -29.0  # (20 + -78) / 2
    lo, hi = o["boot_mean_pnl_ci95"]
    assert lo <= o["mean_pnl_cents"] <= hi


def test_dedup_skips_non_qualifying_first_row(run):
    # row 0 price 0.90 is out of band; the first QUALIFYING row is row 1 (0.80)
    o = run(_market("m1", [0.90, 0.80, 0.80, 0.80, 0.80, 0.80], [1] * 6))
    assert o["n_trades"] == 1
    assert o["expected_wins_if_fair"] == 0.8
    assert o["mean_pnl_cents"] == 20.0


def test_dedup_keeps_first_qualifying_even_if_later_better(run):
    # first qualifying row is a win; later rows lose -> entry is the win
    o = run(_market("m1", [0.80] * 6, [1, 0, 0, 0, 0, 0]))
    assert o["n_trades"] == 1
    assert o["wins"] == 1
    assert o["mean_pnl_cents"] == 20.0
    # and the mirror: first qualifying row is a loss even though later rows win
    o2 = run(_market("m1", [0.80] * 6, [0, 1, 1, 1, 1, 1]))
    assert o2["n_trades"] == 1
    assert o2["wins"] == 0
    assert o2["mean_pnl_cents"] == -80.0


# ---------------------------------------------------------------------------
# gate boundaries (all inclusive) and the no-candidate crash
# ---------------------------------------------------------------------------
def test_band_lower_bound_inclusive(run):
    o = run(_market("m1", [0.75] * 6, [1] * 6))
    assert o["n_trades"] == 1
    assert o["mean_pnl_cents"] == 25.0


def test_band_lower_bound_exclusive_no_candidates(run):
    with pytest.raises(ValueError):
        run(_market("m1", [0.749] * 6, [1] * 6))


def test_band_upper_bound_inclusive(run):
    o = run(_market("m1", [0.85] * 6, [1] * 6))
    assert o["n_trades"] == 1
    assert o["mean_pnl_cents"] == 15.0


def test_band_upper_bound_exclusive_no_candidates(run):
    with pytest.raises(ValueError):
        run(_market("m1", [0.851] * 6, [1] * 6))


def test_tte_boundary_inclusive(run):
    o = run(_market("m1", [0.80] * 6, [1] * 6, tte=120.0))
    assert o["n_trades"] == 1


def test_tte_below_min_no_candidates(run):
    with pytest.raises(ValueError):
        run(_market("m1", [0.80] * 6, [1] * 6, tte=119.999))


def test_tte_zero_clipped_to_one_no_candidates(run):
    with pytest.raises(ValueError):
        run(_market("m1", [0.80] * 6, [1] * 6, tte=0.0))


def test_z_boundary_with_computed_vol(run):
    # strike is derived from the same vol/dt the script uses, so the gate
    # z is exactly the target: pass just above 1.25, fail just below.
    o = run(_market("m1", [0.80] * 6, [1] * 6, z=1.250001))
    assert o["n_trades"] == 1
    with pytest.raises(ValueError):
        run(_market("m1", [0.80] * 6, [1] * 6, z=1.249999))


def test_short_market_vol_nan_excluded(run):
    # 3 rows -> vol NaN -> z NaN -> that market never qualifies; the other
    # market still produces one trade.
    o = run(_market("m1", [0.80] * 6, [1] * 6) + _market("m2", [0.80] * 3, [1] * 3))
    assert o["n_trades"] == 1
    assert o["n_distinct_markets"] == 1


def test_zero_vol_flat_spot_infinite_z_passes(run):
    # vol == 0 and strike != spot -> z = +inf -> passes (no zero-division guard)
    o = run(_flat("m1", price=0.80, outcome=1, strike=99.0))
    assert o["n_trades"] == 1
    assert o["mean_pnl_cents"] == 20.0


# ---------------------------------------------------------------------------
# malformed / empty input
# ---------------------------------------------------------------------------
def test_empty_parquet_raises(run):
    with pytest.raises(ValueError):
        run([])


def test_no_candidates_raises(run):
    # a market that fails the price band entirely -> zero entries -> the
    # bootstrap's np.concatenate([]) raises ValueError instead of a zero result
    with pytest.raises(ValueError):
        run(_market("m1", [0.90] * 6, [1] * 6))


def test_missing_parquet_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "PARQUET", str(tmp_path / "does_not_exist.parquet"))
    monkeypatch.setattr(s, "OUT", str(tmp_path / "out.json"))
    monkeypatch.setattr(s, "N_BOOT", 50)
    monkeypatch.setattr(s, "RNG", np.random.default_rng(1))
    with pytest.raises(FileNotFoundError):
        s.main()


# ---------------------------------------------------------------------------
# statistics: binomial z / p and the verdict branches
# ---------------------------------------------------------------------------
def test_binomial_z_and_p_match_independent_formula(run):
    o = run([r for i in range(20) for r in _market(f"m{i}", [0.76] * 6, [1] * 6)])
    expected, z, p_two = _binomial(o["wins"], [0.76] * o["n_trades"])
    assert o["n_trades"] == 20
    assert o["expected_wins_if_fair"] == round(expected, 2)
    assert o["edge_z_vs_fair_price"] == round(z, 3)
    assert o["p_value_two_sided"] == round(p_two, 4)


def test_verdict_significant_positive(run):
    o = run([r for i in range(20) for r in _market(f"m{i}", [0.76] * 6, [1] * 6)])
    assert o["verdict"] == "SIGNIFICANT-POSITIVE"
    assert o["boot_mean_pnl_ci95"][0] > 0
    assert o["p_value_two_sided"] < 0.05


def test_verdict_negative(run):
    o = run(_market("m1", [0.82] * 6, [0] * 6))
    assert o["verdict"] == "NEGATIVE"
    assert o["mean_pnl_cents"] == -82.0
    assert o["wins"] == 0


def test_verdict_positive_not_significant(run):
    o = run(_market("m1", [0.80] * 6, [1] * 6))
    assert o["mean_pnl_cents"] > 0
    assert o["verdict"] == "POSITIVE-NOT-SIGNIFICANT"


# ---------------------------------------------------------------------------
# determinism, read-only input, and the CI sanity bounds
# ---------------------------------------------------------------------------
def test_deterministic_with_seeded_rng(run):
    rows = _market("m1", [0.80] * 6, [1] * 6) + _market("m2", [0.78] * 4, [0] * 4)
    a = run(rows, n_boot=300, seed=11)
    b = run(rows, n_boot=300, seed=11)
    assert a["boot_mean_pnl_ci95"] == b["boot_mean_pnl_ci95"]
    assert a["boot_total_return_ci95"] == b["boot_total_return_ci95"]
    assert a["verdict"] == b["verdict"]


def test_input_parquet_not_modified(run, tmp_path, monkeypatch):
    pq = tmp_path / "in.parquet"
    pd.DataFrame(_market("m1", [0.80] * 6, [1] * 6), columns=COLS).to_parquet(pq)
    before = pq.read_bytes()
    monkeypatch.setattr(s, "PARQUET", str(pq))
    monkeypatch.setattr(s, "OUT", str(tmp_path / "out.json"))
    monkeypatch.setattr(s, "N_BOOT", 100)
    monkeypatch.setattr(s, "RNG", np.random.default_rng(2))
    s.main()
    assert pq.read_bytes() == before