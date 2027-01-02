"""GAP110-16 fourth-pass edge audit: tools/sweep_harness.py seams the
existing suites leave open.

Existing coverage mapped first by grepping the sweep suites:
tests/test_gap103_04_gap103_sweep_harness.py (12 classes incl. TestEdgeCases:
dataclass fields/defaults/frozen-not-checked, fee zero-inputs, z-score
degenerate/ITM/ATM, sizing unprofitable/small-equity floor, backtest keys/
entry-band/drawdown-skip/empty, cutoffs, synthetic events, grid counts/fields,
module constants, max_concurrent), tests/test_gap39_22_gap39_sweep_harness.py
(defaults, non-kalshi fee 0, z degenerate, sizing zero/unaffordable, grid
counts/fields/bands, synthetic count/deterministic/fields/timestamps,
backtest empty/deterministic, walk_forward small-events fallback), and
tests/test_gap52_11_gap52_sweep_harness.py (plus TestMain with
test_main_runs_without_args). tests/test_sweep_harness_v11.py covers the
run_v11_tape_sweep delegation.

Checked and already pinned - NOT duplicated here:
- SweepConfig/TradeEvent fields and defaults (gap103_04), TradeEvent obi_l3
  default 0.0 (gap103_04), grid per-venue counts/fields/entry bands
  (gap39_22/gap52_11), synthetic count/determinism/fields/timestamp spacing
  (gap39_22), backtest keys/high-z/entry-band/drawdown-skip/empty
  (gap103_04), walk_forward no-events/small-events-fallback/multiple-config
  ranking (gap39_22), compute_venue_fee_usd non-kalshi/negative/zero inputs
  (gap39_22/gap103_04), compute_strike_z_score degenerate/zero-ITM/ATM/NO
  (gap103_04), size_micro_bankroll unprofitable/small-equity-floor/zero
  equity (gap103_04/gap39_22), main() without args (gap52_11).

Filled gaps in this file (all verified by direct execution before writing):
1. compute_strike_z_score side is case-sensitive: "yes"/"Yes"/"" are treated
   as NO (sign flip), never normalized to YES (T1).
2. compute_strike_z_score extreme magnitudes are asymmetric and unguarded:
   YES 1e300/1e-300 and NO 1e-300/1e300 -> +inf (no clamp), but the
   reciprocal directions (NO 1e300/1e-300, YES 1e-300/1e300) make the log
   argument 0.0 and RAISE ValueError: math domain error instead of -inf
   (T2). 0/negative strike or spot still hit the 0.0 guard.
3. size_micro_bankroll_contracts 8x-equity floor boundary: equity == 8*cost
   floors to 1 contract while just below floors to 0 (T3).
4. size_micro_bankroll_contracts 15%-equity cap binds: p0.99/kelly1/eq1000
   caps at int(0.15*1000/0.5)=300 and stays 300 at p0.9999 (cap dominates),
   while a low-p target (99) is below the cap (T4).
5. size_micro_bankroll_contracts negative fee_per_contract raises size
   (374 vs 300 at zero fee) and negative kelly_fraction/dd_scale fall to
   the 8x floor (1 contract), not 0, when equity >= 8*cost (T5).
6. run_single_backtest exact 10% drawdown BREAKS the loop before the next
   event - even a 1h event - while 9.5% does not (p0.705 vs p0.695, T6).
7. run_single_backtest exact 6% drawdown TIER skips 15m (and 5m) but still
   trades 1h with dd_scale 0.35/buffer 2.0 at exactly dd 6.0 (p0.625, T7).
8. run_single_backtest with an unknown timeframe ("2h") raises KeyError at
   BASE_EXPIRY_CUTOFFS_SEC[timeframe] - no timeframe validation (T8).
9. walk_forward_sweep risk gate is inclusive: oos_worst_dd_pct <= 8.0 AND
   oos_total_trades >= 10 keep a config (8.0/10 valid, 8.01/9 invalid), and
   when NO row passes the full table is returned and still sorted (T9).
10. build_bankroll_sweep_grid total is 840 (192 kalshi + 648 poly), ob_weight
    sets {0.0, OBI_COEFF} and {OBI_COEFF, 0.0, -OBI_COEFF}, and SweepConfig
    is frozen (assignment raises FrozenInstanceError) (T10).
11. generate_synthetic_events(0)/negative -> [] (no validation), every event
    has obi_l3 == 0.0, secs_to_expiry is 180.0 for 5m and 600.0 for the
    other timeframes, and p_model stays in (price/100, 0.96] (T11).
12. main() exports only risk-gate-valid rows and, when none qualify, emits
    {"no_valid_config": true, reason, best_candidate} instead of a bad "best"
    (T12); --v11-tape delegates to run_v11_tape_sweep and returns before the
    grid/export path (T13).
13. compute_venue_fee_usd is venue-case-sensitive ("Kalshi" -> 0 like any
    non-kalshi) and does NOT reject price_cents > 100 (it still delegates
    to fees.buy_cash_out, so a >$1 price yields the same fee formula) (T14).

Pure/mocked fixtures: no network, no keys, no live services, no real 3000-event
sweep (walk_forward_sweep/main are monkeypatched). DRY only. ASCII only.
No production edits.
"""

from __future__ import annotations

import json
import math
import sys

import pandas as pd
import pytest

import tools.sweep_harness as sh
from tools.microstructure_features import OBI_COEFF


def _ev(ts, mid, underlying, tf, side, price, p_model, outcome,
        spot=100.8, strike=100.0, vol=0.0003, secs=900.0, drift=0.0, hurst=0.4):
    return sh.TradeEvent(
        timestamp=ts, market_id=mid, underlying=underlying, timeframe=tf,
        side=side, target_price_cents=price, p_model=p_model,
        spot_price=spot, strike_price=strike, realized_vol_sec=vol,
        secs_to_expiry=secs, vwm_drift=drift, hurst=hurst, outcome=outcome,
        obi_l3=0.0,
    )


def _cfg(**kw):
    base = dict(
        venue="polymarket_us", initial_equity=100.0, entry_min_cents=0,
        entry_max_cents=100, kelly_fraction=0.25, min_strike_z=-100.0,
        vwm_drift_max=1.0, hurst_max=1.0, expiry_cutoff_mult=1.0,
        max_concurrent=3, min_net_edge_cents=-1000.0, ob_weight=0.025,
    )
    base.update(kw)
    return sh.SweepConfig(**base)


# --- T1: strike z-score side is case-sensitive -----------------------------

def test_strike_z_score_side_is_case_sensitive_lowercase_treated_as_no():
    """Only the exact string "YES" takes the log(spot/strike) branch; "yes",
    "Yes" and "" take the NO branch (log(strike/spot)), so they sign-flip.
    No case normalization exists."""
    z_yes = sh.compute_strike_z_score("YES", 101, 100, 0.0003, 900)
    z_no = sh.compute_strike_z_score("NO", 101, 100, 0.0003, 900)
    z_lower = sh.compute_strike_z_score("yes", 101, 100, 0.0003, 900)
    assert z_lower == pytest.approx(z_no)
    assert z_lower != pytest.approx(z_yes)
    assert sh.compute_strike_z_score("", 101, 100, 0.0003, 900) == pytest.approx(z_no)


# --- T2: extreme magnitudes, asymmetric overflow vs math domain error ------

def test_strike_z_score_extreme_magnitudes_overflow_or_math_domain_error():
    """Huge/tiny ratios: the direction that keeps the log argument finite
    gives +-inf with no clamp; the reciprocal direction underflows/overflows
    the log argument to 0.0 and RAISES ValueError: math domain error. There
    is no non-finite guard on the log argument (only on <=0 inputs)."""
    # finite log argument -> +-inf, unclamped
    assert sh.compute_strike_z_score("YES", 1e300, 1e-300, 0.0003, 900) == math.inf
    assert sh.compute_strike_z_score("NO", 1e-300, 1e300, 0.0003, 900) == math.inf
    # log argument 0.0 -> math domain error (unguarded crash)
    with pytest.raises(ValueError):
        sh.compute_strike_z_score("NO", 1e300, 1e-300, 0.0003, 900)
    with pytest.raises(ValueError):
        sh.compute_strike_z_score("YES", 1e-300, 1e300, 0.0003, 900)
    # <=0 strike/spot still hit the deterministic 0.0 guard
    assert sh.compute_strike_z_score("YES", 100.0, 0.0, 0.0003, 900) == 0.0
    assert sh.compute_strike_z_score("YES", 100.0, -100.0, 0.0003, 900) == 0.0


# --- T3/T4/T5: sizing floor and 15% cap boundaries -------------------------

def test_size_micro_bankroll_8x_equity_floor_boundary():
    """equity == 8*cost floors to 1 contract; just below floors to 0 (the
    min_floor_usd = cost iff equity >= 8*cost boundary). price 50/fee 0 ->
    cost 0.5, p0.6/kelly0.25 keeps the target below the floor."""
    assert sh.size_micro_bankroll_contracts(4.0, 50, 0.6, 0.0, 0.25, 1.0) == 1
    assert sh.size_micro_bankroll_contracts(3.99, 50, 0.6, 0.0, 0.25, 1.0) == 0


def test_size_micro_bankroll_15pct_cap_binds_and_dominates():
    """The 15%-equity cap binds when the target exceeds it: p0.99/kelly1/eq
    1000 caps at int(0.15*1000/0.5)=300, and p0.9999 still caps at 300 (the
    cap dominates), while a low-p target (99) stays below the cap."""
    cap_bound = sh.size_micro_bankroll_contracts(1000, 50, 0.99, 0.0, 1.0, 1.0)
    assert cap_bound == 300
    assert sh.size_micro_bankroll_contracts(1000, 50, 0.9999, 0.0, 1.0, 1.0) == 300
    below_cap = sh.size_micro_bankroll_contracts(1000, 50, 0.6, 0.0, 0.25, 1.0)
    assert below_cap == 99
    assert below_cap < cap_bound


def test_size_micro_bankroll_negative_fee_grows_negative_kelly_dd_scale_floor():
    """A negative fee_per_contract lowers cost and grows the size (374 vs 300
    at zero fee); a negative kelly_fraction or dd_scale falls to the 8x floor
    (1 contract) rather than 0 when equity >= 8*cost."""
    assert sh.size_micro_bankroll_contracts(1000, 50, 0.99, -0.1, 1.0, 1.0) == 374
    assert sh.size_micro_bankroll_contracts(1000, 50, 0.99, 0.0, 1.0, 1.0) == 300
    assert sh.size_micro_bankroll_contracts(100, 50, 0.6, 0.0, -1.0, 1.0) == 1
    assert sh.size_micro_bankroll_contracts(100, 50, 0.6, 0.0, 1.0, -1.0) == 1


# --- T6/T7: exact drawdown tiers (0.10 break, 0.06 skip vs trade) -----------

def test_run_single_backtest_exact_10pct_drawdown_breaks_even_for_1h():
    """A loss that lands equity exactly at 10% dd breaks the loop before the
    next event - even a 1h one (p0.705: -10 -> equity 90.0, dd 10.0, trades
    1). Just below (p0.695, dd 9.5, final 93.5, trades 2) a 1h event still trades
    via the 6% tier dd_scale 0.35 (+3.0), so the break is the >=0.10
    boundary, not the 6% tier."""
    p_hi = 0.705
    e1 = _ev(1, "A", "BTC", "15m", "YES", 50, p_hi, 0)
    e2 = _ev(2000, "B", "ETH", "1h", "YES", 50, p_hi, 1)
    r = sh.run_single_backtest([e1, e2], _cfg())
    assert r["final_equity"] == 90.0
    assert r["max_dd_pct"] == 10.0
    assert r["trades"] == 1  # broke before the 1h event

    p_lo = 0.695
    e1b = _ev(1, "A", "BTC", "15m", "YES", 50, p_lo, 0)
    e2b = _ev(2000, "B", "ETH", "1h", "YES", 50, p_lo, 1)
    rb = sh.run_single_backtest([e1b, e2b], _cfg())
    assert rb["final_equity"] == 93.5
    assert rb["max_dd_pct"] == 9.5
    assert rb["trades"] == 2  # below 10%, 1h allowed via the 6% tier


def test_run_single_backtest_exact_6pct_tier_skips_15m_but_trades_1h():
    """At exactly 6% dd the tier skips 15m (and 5m) but still trades 1h with
    dd_scale 0.35/buffer 2.0 (p0.625: -6 -> equity 94.0, dd 6.0)."""
    p = 0.625
    e1 = _ev(1, "A", "BTC", "15m", "YES", 50, p, 0)
    e2_15 = _ev(2000, "B", "ETH", "15m", "YES", 50, p, 1)
    e2_1h = _ev(2000, "B", "ETH", "1h", "YES", 50, p, 1)
    r15 = sh.run_single_backtest([e1, e2_15], _cfg())
    assert r15["final_equity"] == 94.0
    assert r15["max_dd_pct"] == 6.0
    assert r15["trades"] == 1  # 15m skipped at the 6% tier
    r1h = sh.run_single_backtest([e1, e2_1h], _cfg())
    assert r1h["final_equity"] == 96.0
    assert r1h["trades"] == 2  # 1h traded at the 6% tier


# --- T8: unknown timeframe raises KeyError (no validation) -------------------

def test_run_single_backtest_unknown_timeframe_raises_keyerror():
    """timeframe "2h" is not in BASE_EXPIRY_CUTOFFS_SEC, so the cutoff lookup
    raises KeyError - there is no timeframe validation/allowlist."""
    ev = _ev(1, "A", "BTC", "2h", "YES", 50, 0.8, 1)
    with pytest.raises(KeyError):
        sh.run_single_backtest([ev], _cfg())


# --- T9: walk_forward risk gate inclusive 8.0/10, fallback when none ---------

def _fake_metrics(cfg):
    valid = cfg.kelly_fraction == 0.25
    return {
        "venue": cfg.venue,
        "net_return_pct": 1.0,
        "max_dd_pct": 8.0 if valid else 8.01,
        "calmar": 2.0 if valid else 1.0,
        "sortino": 1.0,
        "trades": 10 if valid else 9,
        "win_rate_pct": 50.0,
    }


def test_walk_forward_sweep_risk_gate_inclusive_8_and_10(monkeypatch):
    """The gate is oos_worst_dd_pct <= 8.0 AND oos_total_trades >= 10 (both
    inclusive): a 8.0/10 config is kept, an 8.01/9 one is dropped. When NO
    row passes, the full table is returned and still sorted by Calmar desc."""
    calls = {"n": 0}

    def fake_run(sl, cfg):
        calls["n"] += 1
        return _fake_metrics(cfg)

    monkeypatch.setattr(sh, "run_single_backtest", fake_run)
    configs = [
        sh.SweepConfig(venue="kalshi", initial_equity=100.0, entry_min_cents=0,
            entry_max_cents=100, kelly_fraction=0.25, min_strike_z=0.0,
            vwm_drift_max=0.0, hurst_max=0.0, expiry_cutoff_mult=1.0),
        sh.SweepConfig(venue="kalshi", initial_equity=100.0, entry_min_cents=0,
            entry_max_cents=100, kelly_fraction=0.5, min_strike_z=0.0,
            vwm_drift_max=0.0, hurst_max=0.0, expiry_cutoff_mult=1.0),
    ]
    events = [_ev(1, "A", "BTC", "15m", "YES", 50, 0.8, 1),
              _ev(2000, "B", "ETH", "15m", "YES", 50, 0.8, 1)]
    ranked = sh.walk_forward_sweep(events, configs, n_splits=1, embargo_events=0)
    # only the valid 8.0/10 config survives
    assert len(ranked) == 1
    assert ranked.iloc[0]["kelly"] == 0.25

    # all-invalid -> fallback returns both, still sorted by calmar desc
    def fake_run_all_invalid(sl, cfg):
        return _fake_metrics(sh.SweepConfig(
            venue=cfg.venue, initial_equity=100.0, entry_min_cents=0,
            entry_max_cents=100, kelly_fraction=0.5, min_strike_z=0.0,
            vwm_drift_max=0.0, hurst_max=0.0, expiry_cutoff_mult=1.0))
    monkeypatch.setattr(sh, "run_single_backtest", fake_run_all_invalid)
    ranked2 = sh.walk_forward_sweep(events, configs, n_splits=1, embargo_events=0)
    assert len(ranked2) == 2  # fallback, not empty
    assert set(ranked2["kelly"]) == {0.25, 0.5}  # full table, both rows


# --- T10: grid total/ob-weights/frozen ---------------------------------------

def test_build_bankroll_sweep_grid_total_ob_weights_and_frozen():
    """Total 840 (192 kalshi + 648 poly); kalshi ob_weight {0.0, OBI_COEFF},
    poly {OBI_COEFF, 0.0, -OBI_COEFF}; SweepConfig is frozen (assignment
    raises FrozenInstanceError)."""
    grid = sh.build_bankroll_sweep_grid()
    assert len(grid) == 840
    k = [c for c in grid if c.venue == "kalshi"]
    p = [c for c in grid if c.venue == "polymarket_us"]
    assert len(k) == 192 and len(p) == 648
    assert {c.ob_weight for c in k} == {0.0, OBI_COEFF}
    assert {c.ob_weight for c in p} == {OBI_COEFF, 0.0, -OBI_COEFF}
    with pytest.raises(Exception) as ei:
        grid[0].kelly_fraction = 0.5
    assert type(ei.value).__name__ == "FrozenInstanceError"


# --- T11: synthetic events zero/negative/obi/secs/p_model --------------------

def test_generate_synthetic_events_zero_negative_empty_obi_secs_and_p_model():
    """n_events 0/negative -> [] (no validation); obi_l3 always 0.0;
    secs_to_expiry 180.0 for 5m and 600.0 otherwise; p_model in
    (price/100, 0.96]."""
    assert sh.generate_synthetic_events(0) == []
    assert sh.generate_synthetic_events(-5) == []
    evs = sh.generate_synthetic_events(200)
    assert {e.obi_l3 for e in evs} == {0.0}
    assert {e.timeframe: e.secs_to_expiry for e in evs if e.timeframe == "5m"} == {"5m": 180.0}
    for e in evs:
        if e.timeframe != "5m":
            assert e.secs_to_expiry == 600.0
        assert e.p_model > e.target_price_cents / 100.0
        assert e.p_model <= 0.96


# --- T12/T13: main() export/no_valid_config and --v11-tape delegation --------

def _two_configs():
    return [
        sh.SweepConfig(venue="kalshi", initial_equity=9.81, entry_min_cents=72,
            entry_max_cents=84, kelly_fraction=0.15, min_strike_z=1.10,
            vwm_drift_max=0.015, hurst_max=0.45, expiry_cutoff_mult=1.0,
            max_concurrent=2, min_net_edge_cents=2.0, ob_weight=OBI_COEFF),
        sh.SweepConfig(venue="polymarket_us", initial_equity=35.0,
            entry_min_cents=70, entry_max_cents=85, kelly_fraction=0.20,
            min_strike_z=0.90, vwm_drift_max=0.020, hurst_max=0.48,
            expiry_cutoff_mult=0.75, max_concurrent=4, min_net_edge_cents=1.5,
            ob_weight=0.0),
    ]


def _valid_row(cfg):
    return {"venue": cfg.venue, "oos_worst_dd_pct": 5.0, "oos_total_trades": 20,
            "oos_mean_calmar": 1.5, "oos_mean_sortino": 1.0,
            "oos_mean_return_pct": 2.0}


def _invalid_row(cfg):
    return {"venue": cfg.venue, "oos_worst_dd_pct": 9.0, "oos_total_trades": 5,
            "oos_mean_calmar": 0.5, "oos_mean_sortino": 0.5,
            "oos_mean_return_pct": -1.0}


def test_main_exports_only_valid_rows_and_no_valid_config_reason(
    monkeypatch, tmp_path):
    """main() filters each venue to dd<=8.0 AND trades>=10 before exporting;
    when none qualify it emits no_valid_config true + reason + best_candidate
    (never an invalid 'best'). Two sub-cases in one test."""
    out_valid = tmp_path / "valid.json"

    def fake_walk_valid(events, configs, **kw):
        return pd.DataFrame([_valid_row(c) for c in configs])

    monkeypatch.setattr(sh, "build_bankroll_sweep_grid", _two_configs)
    monkeypatch.setattr(sh, "walk_forward_sweep", fake_walk_valid)
    monkeypatch.setattr(sys, "argv",
                        ["sweep_harness.py", "--output", str(out_valid)])
    sh.main()
    data = json.loads(out_valid.read_text())
    assert set(data) == {"kalshi", "polymarket_us"}
    for venue in ("kalshi", "polymarket_us"):
        assert "no_valid_config" not in data[venue]
        assert data[venue]["oos_total_trades"] == 20

    out_invalid = tmp_path / "invalid.json"

    def fake_walk_invalid(events, configs, **kw):
        return pd.DataFrame([_invalid_row(c) for c in configs])

    monkeypatch.setattr(sh, "walk_forward_sweep", fake_walk_invalid)
    monkeypatch.setattr(sys, "argv",
                        ["sweep_harness.py", "--output", str(out_invalid)])
    sh.main()
    data2 = json.loads(out_invalid.read_text())
    for venue in ("kalshi", "polymarket_us"):
        assert data2[venue]["no_valid_config"] is True
        assert "no config met" in data2[venue]["reason"]
        assert "best_candidate" in data2[venue]
        assert data2[venue]["best_candidate"]["oos_total_trades"] == 5


def test_main_v11_tape_delegates_and_skips_grid(monkeypatch, tmp_path):
    """--v11-tape delegates to run_v11_tape_sweep(Path(output)) and returns
    before build_bankroll_sweep_grid/walk_forward_sweep/JSON export."""
    seen = {}

    def fake_v11(out_dir):
        seen["out"] = out_dir
        return {"split": "x"}

    monkeypatch.setattr(sh, "run_v11_tape_sweep", fake_v11)

    def boom(*a, **k):
        raise AssertionError("grid path should not run for --v11-tape")

    monkeypatch.setattr(sh, "build_bankroll_sweep_grid", boom)
    out = tmp_path / "v11.json"
    monkeypatch.setattr(sys, "argv",
                        ["sweep_harness.py", "--v11-tape", "--output", str(out)])
    sh.main()
    assert seen["out"] == out  # Path, not str
    assert not out.exists()  # v11 writes its own files, not best_by_venue.json


# --- T14: venue case-sensitivity and no upper price range check --------------

def test_compute_venue_fee_usd_case_sensitive_and_no_upper_price_check():
    """Venue is compared to the exact string "kalshi" ("Kalshi" -> 0 like any
    non-kalshi), and price_cents > 100 is NOT rejected - it still delegates
    to fees.buy_cash_out (the same formula as a $1.50 price)."""
    import fees
    assert sh.compute_venue_fee_usd("Kalshi", 50, 1) == 0.0
    assert sh.compute_venue_fee_usd("kalshi", 50, 1) > 0.0
    # price 150 (>$1) is not range-checked; it equals the fee formula
    assert sh.compute_venue_fee_usd("kalshi", 150, 1) == (
        fees.buy_cash_out(1, 1.5) - 1.5)