"""Tests for tools/stat_significance_gate.py (Phase 2 significance gate).

ALL rows in this file are SYNTHETIC and exist only to test the arithmetic of
the gate. They are never evidence about any venue's fills.
"""
import json

import numpy as np
import pandas as pd
import pytest

from tools.stat_significance_gate import (
    REQUIRED_FILL_COLUMNS,
    MAKER_FREE_SERIES,
    benjamini_hochberg,
    geometric_block_lengths,
    rows_from_honest_fill_simulator,
    bootstrap_ev_lcb,
    bucket_gate_view,
    bucket_counts,
    equity_metrics,
    fee_cents_series,
    honest_fill_pnl_cents,
    load_capture_slices,
    maker_fee_cents_per_contract,
    normalize_fill_frame,
    pass_criteria,
    read_fill_partitions,
    sample_gate,
    stationary_block_bootstrap,
    stationary_block_indices,
    sweep_subbands_with_fdr,
    trade_level_statistics,
    write_fill_partition,
)


# -- synthetic fixtures (NOT evidence) ---------------------------------------

def make_fills(n=60, venue="kalshi", ticker="KXBTC15M-26DEC03-X", timeframe="15m",
               seed=0, filled=True, pnl_cents=5.0, price_cents=80.0,
               markout30=0.5, outcome_rate=0.87):
    """Synthetic honest-fill rows, one per simulated window."""
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "venue": [venue] * n,
        "ticker": [ticker] * n,
        "timeframe": [timeframe] * n,
        "side": ["YES"] * n,
        "entry_price_cents": [float(price_cents)] * n,
        "filled": [filled] * n,
        "pnl_cents": [float(pnl_cents)] * n,
        "outcome": [(1.0 if rng.random() < outcome_rate else 0.0) for _ in range(n)],
        "markout_1s_cents": [markout30 / 3.0] * n,
        "markout_5s_cents": [markout30 * 0.6] * n,
        "markout_30s_cents": [float(markout30)] * n,
        "markout_60s_cents": [markout30 * 1.2] * n,
        "sweep_or_noise": ["sweep"] * n,
        "window_id": [f"W{i:04d}" for i in range(n)],
    })


# -- fee math per venue ------------------------------------------------------

@pytest.mark.parametrize("ticker", ["KXBTC15M-26DEC03-A", "KXETH15M-26DEC03-B"])
def test_kalshi_maker_fee_zero_on_quadratic_series(ticker):
    assert maker_fee_cents_per_contract("kalshi", 80, ticker) == 0.0
    assert "KXBTC15M" in MAKER_FREE_SERIES and "KXETH15M" in MAKER_FREE_SERIES


def test_polymarket_us_maker_fee_zero():
    assert maker_fee_cents_per_contract("polymarket_us", 80, None) == 0.0


def test_unknown_kalshi_series_fails_closed():
    with pytest.raises(ValueError):
        maker_fee_cents_per_contract("kalshi", 80, "KXBTC5M-26DEC03-A")


def test_unknown_venue_fails_closed():
    with pytest.raises(ValueError):
        maker_fee_cents_per_contract("betfair", 80, "X")


def test_net_pnl_subtracts_supplied_fee():
    rows = make_fills(n=5, pnl_cents=50.0)
    rows["fee_cents"] = 2.0
    net = honest_fill_pnl_cents(normalize_fill_frame(rows))
    assert np.allclose(net.to_numpy(), 48.0)
    assert np.allclose(fee_cents_series(rows).to_numpy(), 2.0)


def test_net_pnl_zero_fee_on_maker_free_series_with_contracts():
    rows = make_fills(n=4, pnl_cents=20.0)
    rows["contracts"] = 3.0
    assert np.allclose(fee_cents_series(rows).to_numpy(), 0.0)
    assert np.allclose(honest_fill_pnl_cents(rows).to_numpy(), 20.0)


def test_unfilled_rows_do_not_enter_pnl_stats():
    rows = make_fills(n=10, filled=True)
    rows.loc[rows.index[:4], "filled"] = False
    assert len(honest_fill_pnl_cents(rows)) == 6


# -- normalize / schema guard -------------------------------------------------

def test_normalize_rejects_missing_core_columns():
    bad = make_fills(n=3).drop(columns=["window_id"])
    with pytest.raises(ValueError):
        normalize_fill_frame(bad)


def test_missing_markout_horizon_becomes_nan_not_an_error():
    from tools.stat_significance_gate import MARKOUT_COLUMNS
    rows = make_fills(n=3).drop(columns=["markout_60s_cents"])
    out = normalize_fill_frame(rows)
    for col in MARKOUT_COLUMNS:
        assert col in out.columns
    assert out["markout_60s_cents"].isna().all()


def test_normalize_fills_missing_optional_columns():
    out = normalize_fill_frame(make_fills(n=3))
    for col in ("contracts", "fee_cents", "entry_ts"):
        assert col in out.columns


def test_venue_alias_normalization():
    rows = make_fills(n=3, venue="Polymarket-US", ticker="cpcbtc", timeframe="15m")
    out = normalize_fill_frame(rows)
    assert set(out["venue"].unique()) == {"polymarket_us"}


# -- sample floor gate --------------------------------------------------------

def test_sample_gate_blocks_small_set():
    gate = sample_gate(make_fills(n=20, seed=1))
    b = gate["buckets"]["kalshi|15m"]
    assert b["has_data"] and b["n_filled"] == 20
    assert gate["global"]["blocked"] and not gate["global"]["promote"]
    assert any("kalshi|15m" in r for r in gate["global"]["reasons"])


def test_sample_gate_blocks_on_expiry_floor_even_with_many_fills():
    rows = make_fills(n=300, seed=2)
    rows["window_id"] = [f"W{i}" for i in range(50)] * 6  # 50 distinct windows
    gate = sample_gate(rows)
    b = gate["buckets"]["kalshi|15m"]
    assert b["meets_fill_floor"] and not b["meets_expiry_floor"]
    assert gate["global"]["blocked"]


def test_sample_gate_promotes_a_floored_bucket():
    rows = make_fills(n=300, seed=3)  # 300 distinct resolved windows
    gate = sample_gate(rows)
    b = gate["buckets"]["kalshi|15m"]
    assert b["meets_fill_floor"] and b["meets_expiry_floor"]
    assert gate["global"]["promote"] and not gate["global"]["blocked"]
    # other declared buckets have no data: reported, not silently "met"
    assert "kalshi|5m" in gate["global"]["empty_buckets"]
    assert gate["global"]["n_buckets_at_floor"] == 1


def test_sample_gate_blocks_empty_dataset():
    gate = sample_gate(pd.DataFrame(columns=REQUIRED_FILL_COLUMNS))
    assert gate["global"]["blocked"] and not gate["global"]["promote"]


def test_sample_gate_unknown_bucket_blocks():
    # timeframe outside the declared 5m/15m/1h/1d grid = unsourced bucket
    rows = make_fills(n=400, ticker="KXBTC5M-26DEC03-A", timeframe="2m", seed=4)
    gate = sample_gate(rows)
    assert gate["global"]["blocked"]
    assert "kalshi|2m" in gate["buckets"]


def test_bucket_counts_underlyings_and_markets():
    c = bucket_counts(make_fills(n=7, seed=5))[("kalshi", "15m")]
    assert c["n_filled"] == 7 and c["n_distinct_markets"] == 1


def test_bucket_gate_view_scoped_to_bucket():
    gate = sample_gate(make_fills(n=20, seed=6))
    view = bucket_gate_view(gate, "kalshi", "15m")
    assert view["global"]["blocked"]
    good = bucket_gate_view(sample_gate(make_fills(n=300, seed=7)), "polymarket_us", "15m")
    assert good["global"]["blocked"]  # no data in that bucket


# -- stationary block bootstrap -----------------------------------------------

def test_block_lengths_are_geometric_with_requested_mean():
    rng = np.random.default_rng(2)
    lengths = geometric_block_lengths(5.0, 20_000, rng)
    assert lengths.min() >= 1
    assert lengths.dtype.kind == "i"
    assert abs(lengths.mean() - 5.0) < 0.5


def test_stationary_block_indices_shape_and_range():
    idx = stationary_block_indices(97, 12.0, np.random.default_rng(1))
    assert idx.shape == (97,)
    assert idx.min() >= 0 and idx.max() < 97


def test_stationary_blocks_preserve_local_dependence():
    # Runs must be contiguous on the circle: resampling an AR(1) block-wise
    # keeps its runs, so the block bootstrap's replicate-mean spread must be
    # materially WIDER than the naive sigma/sqrt(n) an iid resample reports.
    # (An iid bootstrap ignores serial dependence and understates the
    # uncertainty; that widening is exactly what keeps the LCB honest.)
    phi, n = 0.9, 600
    x = np.empty(n)
    x[0] = 0.0
    rng = np.random.default_rng(77)
    for i in range(1, n):
        x[i] = phi * x[i - 1] + rng.normal()
    naive_std = float(np.std(x, ddof=1) / np.sqrt(n))
    iid = stationary_block_bootstrap(x, n_boot=4000, mean_block=1.0, seed=1)
    blk = stationary_block_bootstrap(x, n_boot=4000, mean_block=25.0, seed=1)
    # iid resampling reproduces the naive standard error
    assert iid["std"] == pytest.approx(naive_std, rel=0.25)
    # long blocks of a dependent series sit well above the naive figure
    assert blk["std"] > 1.5 * naive_std
    assert blk["lcb95"] < blk["mean"] < blk["ucb95"]
    # replicate means stay centred on the sample mean
    assert abs(blk["boot_mean"] - blk["mean"]) < 4 * blk["std"]


def test_stationary_block_indices_are_contiguous_runs():
    idx = stationary_block_indices(200, 20.0, np.random.default_rng(1))
    assert idx.shape == (200,)
    diffs = np.diff(idx)
    steps = (diffs == 1) | ((diffs == 1 - 200))       # mod-n wrap counts as +1
    # most positions continue the previous run rather than restarting
    assert steps.mean() > 0.8
    # ... and restarts land on arbitrary indices, not a shifted copy
    assert (~steps).sum() >= 3


def test_mean_block_one_is_iid_resampling():
    idx = stationary_block_indices(60, 1.0, np.random.default_rng(4))
    diffs = np.diff(idx)
    assert not np.all(diffs == 1)                     # not one long run
    assert len(set(idx.tolist())) > 5


def test_long_blocks_widen_the_ci_relative_to_short_blocks():
    # Same deterministic sample with a clustered positive regime, longer
    # blocks keep the clustering -> wider confidence interval.
    rng = np.random.default_rng(2)
    x = rng.normal(0.0, 1.0, 800)
    x[:200] += 2.0                     # a clustered positive regime
    short = stationary_block_bootstrap(x, n_boot=4000, mean_block=4.0, seed=7)
    long = stationary_block_bootstrap(x, n_boot=4000, mean_block=64.0, seed=7)
    assert (long["ucb95"] - long["lcb95"]) > (short["ucb95"] - short["lcb95"])
    assert long["lcb95"] < short["lcb95"]


def test_bootstrap_is_fast_enough_for_10k_iterations():
    # The gate's headline setting is 10,000 iterations; it must not take
    # minutes on a real bucket (regression guard for the vectorised layout).
    x = np.random.default_rng(3).normal(1.0, 20.0, 400)
    import time
    t0 = time.perf_counter()
    stationary_block_bootstrap(x, n_boot=10_000, mean_block=8.0, seed=1)
    assert time.perf_counter() - t0 < 20.0


def test_stationary_block_indices_mean_block_one_is_iid():
    idx = stationary_block_indices(50, 1.0, np.random.default_rng(4))
    # a full shifted copy (block = n) would be perfectly monotone; iid is not
    assert not np.all(np.diff(idx) == 1)
    assert len(set(idx.tolist())) > 5


def test_bootstrap_lcb_of_known_normal_sample_within_tolerance():
    # x ~ N(mu=5, sd=2), n=4000 -> analytic LCB95 = 5 - 1.96*2/sqrt(4000).
    x = np.random.default_rng(11).normal(5.0, 2.0, 4000)
    res = stationary_block_bootstrap(x, n_boot=2000, mean_block=1.0, seed=11)
    analytic = 5.0 - 1.96 * 2.0 / np.sqrt(4000)
    assert res["n"] == 4000 and res["mean_block"] == 1.0
    assert abs(res["lcb95"] - analytic) < 0.12
    assert res["lcb95"] < res["mean"] < res["ucb95"]
    assert res["frac_below_zero"] < 0.01


def test_bootstrap_is_seedable_and_deterministic():
    x = np.random.default_rng(3).normal(1.0, 20.0, 400)
    a = stationary_block_bootstrap(x, n_boot=200, mean_block=4.0, seed=5)
    b = stationary_block_bootstrap(x, n_boot=200, mean_block=4.0, seed=5)
    c = stationary_block_bootstrap(x, n_boot=200, mean_block=4.0, seed=6)
    assert a["lcb95"] == b["lcb95"]
    assert a["lcb95"] != c["lcb95"]


def test_bootstrap_default_mean_block_is_short_relative_to_n():
    x = np.random.default_rng(4).normal(0.0, 1.0, 2500)
    res = stationary_block_bootstrap(x, n_boot=50, seed=1)
    assert res["mean_block"] == pytest.approx(50.0)  # ceil(sqrt(2500))


def test_bootstrap_negative_mean_mostly_below_zero():
    x = np.random.default_rng(9).normal(-3.0, 2.0, 800)
    res = stationary_block_bootstrap(x, n_boot=2000, mean_block=1.0, seed=9)
    assert res["mean"] < 0 and res["frac_below_zero"] > 0.95
    assert res["lcb95"] < 0


def test_bootstrap_of_empty_series_is_nan():
    res = stationary_block_bootstrap([], n_boot=100, seed=1)
    assert np.isnan(res["lcb95"]) and res["n"] == 0


def test_bootstrap_ev_lcb_reports_per_contract():
    rows = make_fills(n=200, pnl_cents=4.0, price_cents=80.0, seed=8)
    res = bootstrap_ev_lcb(normalize_fill_frame(rows), n_boot=500, seed=2)
    assert res["n"] == 200
    assert res["ev_cents_per_contract"] == pytest.approx(4.0)
    # 200 identical +4c rows: every block replicate has the same mean
    assert res["lcb95_cents_per_contract"] == pytest.approx(4.0)


# -- Benjamini-Hochberg FDR --------------------------------------------------

BH_P = [0.001, 0.008, 0.039, 0.041, 0.042, 0.06, 0.074, 0.205, 0.212, 0.216]
BH_P_ADJ = [0.010, 0.040, 0.084, 0.084, 0.084, 0.100, 0.1057142857,
           0.216, 0.216, 0.216]


def test_bh_fdr_hand_computed_example():
    res = benjamini_hochberg(BH_P, alpha=0.05)
    assert res["reject"].tolist() == [True, True] + [False] * 8
    assert np.allclose(res["p_adjusted"], BH_P_ADJ, atol=1e-9)


def test_bh_fdr_alpha_sensitivity():
    strict = benjamini_hochberg(BH_P, alpha=0.01)
    assert strict["reject"].tolist() == [True] + [False] * 9


def test_bh_fdr_no_false_positives_on_large_p():
    p = [0.30, 0.45, 0.61, 0.72]
    res = benjamini_hochberg(p, alpha=0.05)
    assert not res["reject"].any()
    # every adjusted p collapses to the largest raw p's rank factor (0.72)
    assert np.allclose(res["p_adjusted"], [0.72, 0.72, 0.72, 0.72])


def test_bh_fdr_single_test_and_empty():
    assert benjamini_hochberg([0.02], alpha=0.05)["reject"][0]
    assert not benjamini_hochberg([0.20], alpha=0.05)["reject"][0]
    assert benjamini_hochberg([], alpha=0.05)["n_tests"] == 0


# -- equity metrics (Sharpe / Calmar / max drawdown) -------------------------

def test_equity_metrics_known_series():
    m = equity_metrics([10.0, -5.0, 10.0, -5.0], [50.0] * 4)
    assert m["n_trades"] == 4
    assert m["mean_net_pnl_cents"] == pytest.approx(2.5)
    # curve 1 -> 1.2 -> 1.08 -> 1.296 -> 1.1664; deepest dip 1.08 under 1.2
    assert m["max_dd_pct"] == pytest.approx(10.0, abs=0.05)
    assert m["sharpe"] == pytest.approx(0.288675, rel=1e-4)
    # total return 16.64% / 10% dd
    assert m["calmar"] == pytest.approx(1.664, rel=1e-3)
    assert m["win_rate_pct"] == 50.0


def test_equity_metrics_monotonic_positive_has_zero_dd():
    m = equity_metrics([1.0, 1.0, 1.0], [50.0] * 3)
    assert m["max_dd_pct"] == 0.0 and m["mean_net_pnl_cents"] == 1.0


def test_equity_metrics_empty():
    m = equity_metrics([], [])
    assert m["n_trades"] == 0 and np.isnan(m["mean_net_pnl_cents"])


# -- pass criteria -----------------------------------------------------------

def _good_bucket(seed=21):
    rows = make_fills(n=300, seed=seed, pnl_cents=6.0, markout30=1.0,
                      price_cents=80.0)
    rows["contracts"] = 1.0
    gate = sample_gate(rows)
    view = bucket_gate_view(gate, "kalshi", "15m")
    stats = trade_level_statistics(normalize_fill_frame(rows))["kalshi|15m"]
    return stats, view


def test_pass_criteria_go_when_all_conditions_hold():
    stats, view = _good_bucket()
    verdict = pass_criteria({"bucket": "kalshi|15m"}, view,
                            lcb95_cents_per_contract=0.5,
                            markout_30s_cents=stats["mean_markout_30s_cents"],
                            expiry_markout_cents=stats["expiry_markout_cents"],
                            max_dd_pct=stats["max_dd_pct"])
    assert verdict["verdict"] == "GO" and verdict["ready"]
    assert verdict["reasons"] == []


def test_pass_criteria_no_go_on_non_positive_lcb():
    stats, view = _good_bucket()
    verdict = pass_criteria({}, view, lcb95_cents_per_contract=-0.01,
                            markout_30s_cents=1.0, expiry_markout_cents=1.0,
                            max_dd_pct=1.0)
    assert verdict["verdict"] == "NO-GO"
    assert any("LCB95" in r for r in verdict["reasons"])


def test_pass_criteria_no_go_on_non_positive_markouts():
    stats, view = _good_bucket()
    for kw in ({"markout_30s_cents": -0.2, "expiry_markout_cents": 1.0},
              {"markout_30s_cents": 1.0, "expiry_markout_cents": None},
              {"markout_30s_cents": None, "expiry_markout_cents": 1.0}):
        verdict = pass_criteria({}, view, lcb95_cents_per_contract=0.5,
                                max_dd_pct=1.0, **kw)
        assert verdict["verdict"] == "NO-GO"


def test_pass_criteria_no_go_outside_tiered_equity_shield():
    stats, view = _good_bucket()
    verdict = pass_criteria({}, view, lcb95_cents_per_contract=0.5,
                            markout_30s_cents=1.0, expiry_markout_cents=1.0,
                            max_dd_pct=12.5)
    assert verdict["verdict"] == "NO-GO"
    assert any("drawdown" in r for r in verdict["reasons"])


def test_pass_criteria_no_go_below_sample_floor():
    gate = sample_gate(make_fills(n=20, seed=31))
    verdict = pass_criteria({}, bucket_gate_view(gate, "kalshi", "15m"),
                            lcb95_cents_per_contract=0.5, markout_30s_cents=1.0,
                            expiry_markout_cents=1.0, max_dd_pct=1.0)
    assert verdict["verdict"] == "NO-GO"
    assert any("sample_floor" in r for r in verdict["reasons"])


# -- Parquet partition round-trip ---------------------------------------------

def test_parquet_partition_round_trip(tmp_path):
    rows = make_fills(n=40, seed=41)
    rows["contracts"] = 1.0
    written = write_fill_partition(rows, root=tmp_path, part="p1")
    assert len(written) == 1
    rel = written[0].relative_to(tmp_path).as_posix()
    assert rel == "venue=kalshi/timeframe=15m/part-p1.parquet"

    back = read_fill_partitions(root=tmp_path)
    assert len(back) == len(rows)
    assert np.allclose(back["entry_price_cents"], rows["entry_price_cents"])
    assert np.allclose(back["pnl_cents"], rows["pnl_cents"])
    assert back["filled"].all()
    assert (back["window_id"] == rows["window_id"]).all()
    assert list(back["outcome"]) == list(rows["outcome"])


def test_parquet_reader_filters_by_venue_and_timeframe(tmp_path):
    k = make_fills(n=20, seed=42, venue="kalshi", timeframe="15m")
    p = make_fills(n=20, seed=43, venue="polymarket_us", ticker="cpcbtc",
                   timeframe="1h")
    b = make_fills(n=20, seed=44, venue="kalshi", timeframe="5m",
                   ticker="KXBTC5M-x")
    write_fill_partition(pd.concat([k, p, b], ignore_index=True), root=tmp_path)
    assert len(read_fill_partitions(root=tmp_path)) == 60
    assert len(read_fill_partitions(root=tmp_path, venue="kalshi")) == 40
    assert len(read_fill_partitions(root=tmp_path, timeframe="1h")) == 20
    got = read_fill_partitions(root=tmp_path, venue="polymarket_us",
                               timeframe="1h")
    assert len(got) == 20 and set(got["venue"]) == {"polymarket_us"}


def test_parquet_reader_of_empty_root_returns_empty_schema(tmp_path):
    empty = read_fill_partitions(root=tmp_path / "nothing-here")
    assert empty.empty
    for col in REQUIRED_FILL_COLUMNS:
        assert col in empty.columns


def test_parquet_write_empty_frame_writes_nothing(tmp_path):
    assert write_fill_partition(pd.DataFrame(columns=REQUIRED_FILL_COLUMNS),
                                root=tmp_path) == []


# -- jsonl capture-slice ingestion --------------------------------------------

def test_jsonl_slice_ingestion_skips_non_fill_records(tmp_path):
    good = make_fills(n=3, seed=51).to_dict("records")
    path = tmp_path / "slice.jsonl"
    lines = [{"record_type": "meta", "note": "not a fill"}]
    lines += good
    path.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    df = load_capture_slices(str(path))
    assert len(df) == 3
    assert list(df["window_id"]) == [r["window_id"] for r in good]


def test_jsonl_slice_ingestion_glob_string(tmp_path):
    rows = make_fills(n=2, seed=52).to_dict("records")
    for name in ("a.jsonl", "b.jsonl"):
        (tmp_path / name).write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n")
    assert len(load_capture_slices(str(tmp_path / "*.jsonl"))) == 4


def test_jsonl_empty_slice_returns_empty_frame(tmp_path):
    (tmp_path / "empty.jsonl").write_text("\n \n")
    df = load_capture_slices(str(tmp_path / "empty.jsonl"))
    assert df.empty and "window_id" in df.columns


# -- end-to-end bucket evaluation ---------------------------------------------

def test_evaluate_bucket_reports_blocked_below_floor():
    from tools.stat_significance_gate import evaluate_bucket
    rows = make_fills(n=20, seed=61)
    rep = evaluate_bucket(normalize_fill_frame(rows), "kalshi", "15m",
                          n_boot=200, seed=1)
    assert rep["bucket"] == "kalshi|15m"
    assert rep["criteria"]["verdict"] == "NO-GO"
    assert any(c["name"] == "sample_floor" and not c["pass"]
               for c in rep["criteria"]["checks"])


def test_evaluate_bucket_positive_synthetic_goes_go():
    from tools.stat_significance_gate import evaluate_bucket
    rows = make_fills(n=300, seed=62, pnl_cents=6.0, price_cents=80.0,
                      markout30=1.0)
    rep = evaluate_bucket(normalize_fill_frame(rows), "kalshi", "15m",
                          n_boot=300, seed=2)
    assert rep["bootstrap"]["ev_cents_per_contract"] == pytest.approx(6.0)
    assert rep["criteria"]["verdict"] == "GO"


# -- honest_fill_simulator adapter (synthetic simulator-shaped rows) ----------

SIM_ROWS = [
    {"ticker": "KXBTC15M-26DEC03-A", "entry_ts_ms": 1000, "tte_at_entry_s": 400.0,
     "entry_price_c": 80, "order_size": 25.0, "queue_ahead": 40.0,
     "filled": True, "fill_ts_ms": 2000, "fill_price_c": 80,
     "fill_class": "informed_sweep", "expiry_payout_c": 100.0,
     "expiry_pnl_c": 20.0, "result": "yes",
     "mid_markout_1g_c": -1.5, "mid_markout_5g_c": -1.0,
     "mid_markout_30g_c": 0.5, "mid_markout_60g_c": 1.0},
    {"ticker": "KXBTC15M-26DEC03-B", "entry_ts_ms": 1000, "entry_price_c": 82,
     "order_size": 25.0, "queue_ahead": 10.0, "filled": False,
     "fill_class": None, "result": None},
    {"ticker": "KXBTC15M-26DEC03-C", "entry_ts_ms": 1000, "entry_price_c": 79,
     "order_size": 25.0, "queue_ahead": 5.0, "filled": True, "fill_ts_ms": 1500,
     "fill_price_c": 79, "fill_class": "noise", "expiry_payout_c": 0.0,
     "expiry_pnl_c": -79.0, "result": "no", "mid_markout_30g_c": -0.5},
]


def test_adapter_maps_simulator_rows_to_canonical_schema():
    df = rows_from_honest_fill_simulator(SIM_ROWS)
    assert list(df["venue"]) == ["kalshi"] * 3
    assert set(df["timeframe"]) == {"15m"}
    assert set(df["side"]) == {"YES"}
    # window_id = ticker: one fill observation per window
    assert list(df["window_id"]) == [r["ticker"] for r in SIM_ROWS]
    # per-contract gross pnl * order_size -> whole-fill pnl
    assert df.loc[0, "pnl_cents"] == pytest.approx(20.0 * 25.0)
    assert df.loc[2, "pnl_cents"] == pytest.approx(-79.0 * 25.0)
    # result 'yes'/'no'/None -> 1.0/0.0/NaN
    assert df.loc[0, "outcome"] == 1.0 and df.loc[2, "outcome"] == 0.0
    assert pd.isna(df.loc[1, "outcome"])
    # mid markouts become the canonical markout columns
    assert df.loc[0, "markout_30s_cents"] == pytest.approx(0.5)
    assert df.loc[2, "markout_30s_cents"] == pytest.approx(-0.5)
    assert list(df["sweep_or_noise"])[:1] == ["sweep"]
    assert df.loc[2, "sweep_or_noise"] == "noise"
    assert list(df["filled"]) == [True, False, True]
    assert list(df["contracts"]) == [25.0] * 3


def test_adapter_unresolved_result_never_counts_as_resolved_expiry():
    df = rows_from_honest_fill_simulator(SIM_ROWS)
    gate = sample_gate(df)
    b = gate["buckets"]["kalshi|15m"]
    # 2 fills, but only 2 resolved expiries (window C is resolved, window B not)
    assert b["n_filled"] == 2
    assert b["n_resolved_expiries"] == 2
    assert b["n_distinct_windows"] == 3
    assert gate["global"]["blocked"]


def test_adapter_preserves_extra_simulator_columns():
    rows = [dict(SIM_ROWS[0], mid_ref_30g_c=80.5, micro_markout_30g_c=0.4)]
    df = rows_from_honest_fill_simulator(rows)
    assert df.loc[0, "mid_ref_30g_c"] == pytest.approx(80.5)
    assert df.loc[0, "micro_markout_30g_c"] == pytest.approx(0.4)


def test_adapter_round_trips_through_parquet(tmp_path):
    df = rows_from_honest_fill_simulator(SIM_ROWS)
    write_fill_partition(df, root=tmp_path)
    back = read_fill_partitions(root=tmp_path)
    assert len(back) == 3
    assert back.loc[0, "markout_30s_cents"] == pytest.approx(0.5)
    assert back["filled"].tolist() == [True, False, True]
    # unresolved outcome survives as NaN, not a fabricated 0
    assert pd.isna(back.loc[1, "outcome"])
    # markout_1s on the unfilled row stays NaN
    assert pd.isna(back.loc[1, "markout_1s_cents"])


def test_adapter_rejects_rows_without_ticker():
    with pytest.raises(ValueError):
        rows_from_honest_fill_simulator([{"filled": True}])


# -- sub-band sweep + FDR across bands ----------------------------------------

def make_banded_fills(band_edges, pnl_by_band, seed=0, per_band=120):
    """Synthetic rows with a different PnL level per entry-price sub-band."""
    rng = np.random.default_rng(seed)
    frames = []
    for i, (lo, hi) in enumerate(band_edges):
        n = per_band
        price = (lo + hi) / 2.0
        rows = make_fills(n=n, seed=seed + i + 1, pnl_cents=pnl_by_band[i],
                          price_cents=price)
        rows["entry_price_cents"] = price
        rows["window_id"] = [f"B{i}-W{j:04d}" for j in range(n)]
        frames.append(rows)
    return pd.concat(frames, ignore_index=True)


def test_sweep_subbands_separates_a_true_positive_from_noise():
    df = make_banded_fills([(70, 75), (75, 80), (80, 85)],
                           [6.0, 0.0, 6.0], seed=11)
    # the middle band is pure noise (zero PnL): its p must not survive BH
    res = sweep_subbands_with_fdr(normalize_fill_frame(df), n_boot=600, seed=4)
    by_band = {b["band"]: b for b in res["bands"]}
    assert set(by_band) == {"70-75c", "75-80c", "80-85c"}
    assert by_band["70-75c"]["fdr_survives"]
    assert by_band["80-85c"]["fdr_survives"]
    assert not by_band["75-80c"]["fdr_survives"]
    assert not by_band["75-80c"]["promotable"]
    assert res["n_promotable"] == 2
    assert res["surviving_bands"] == ["70-75c", "80-85c"]


def test_sweep_subbands_fdr_corrects_many_marginal_bands():
    # Three marginal positive bands (small mean, wide noise): individually
    # each may look positive, but FDR must stop at most a subset - and the
    # corrected p-values must be >= the raw ones.
    rng = np.random.default_rng(5)
    frames = []
    for i, (lo, hi) in enumerate([(70, 75), (75, 80), (80, 85)]):
        n = 100
        price = (lo + hi) / 2.0
        rows = make_fills(n=n, seed=7 + i, pnl_cents=1.0, price_cents=price)
        rows["entry_price_cents"] = price
        rows["pnl_cents"] = rng.normal(1.0, 25.0, n)
        rows["window_id"] = [f"C{i}-W{j:04d}" for j in range(n)]
        frames.append(rows)
    res = sweep_subbands_with_fdr(normalize_fill_frame(pd.concat(frames)),
                                  n_boot=800, seed=9)
    for b in res["bands"]:
        assert b["p_adjusted"] >= b["p_value"] - 1e-12
        assert b["promotable"] == (b["fdr_survives"] and b["p_value"] < 0.05)


def test_sweep_subbands_empty_band_reports_p_one():
    df = make_banded_fills([(70, 75)], [3.0], seed=3, per_band=40)
    df = df[df["entry_price_cents"] >= 80]     # leave 75-80c empty
    res = sweep_subbands_with_fdr(normalize_fill_frame(df), n_boot=200, seed=1)
    empty = [b for b in res["bands"] if b["band"] == "75-80c"][0]
    assert empty["n"] == 0 and empty["p_value"] == 1.0
    assert not empty["promotable"]
    assert not empty["fdr_survives"]


def test_sweep_subbands_p_value_is_corrected_and_bounded():
    # an all-positive band must not report p = 0 (the +1/+1 correction)
    df = make_banded_fills([(70, 75)], [10.0], seed=21, per_band=100)
    res = sweep_subbands_with_fdr(normalize_fill_frame(df), n_boot=400, seed=2)
    b = res["bands"][0]
    assert 0.0 < b["p_value"] < 0.05
    assert b["p_value"] == pytest.approx(1.0 / (400 + 1.0))
    assert b["promotable"]


def test_adapter_default_venue_override():
    rows = [dict(SIM_ROWS[0], venue="polymarket_us", ticker="cpcbtc-updown-15m-x")]
    df = rows_from_honest_fill_simulator(rows)
    assert df.loc[0, "venue"] == "polymarket_us"
    assert df.loc[0, "timeframe"] == "15m"