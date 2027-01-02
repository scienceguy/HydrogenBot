#!/usr/bin/env python3
"""GAP110-17 DRY-only fourth-pass edge audit for tools/stat_significance_gate.py.

Target scope: tools/stat_significance_gate.py (958 lines, 30 functions)

Filled gaps (verified against the existing passes: test_stat_significance_gate
63, GAP100-01 33, GAP101-03 34, GAP102-03 92, GAP103-02 65, GAP104-02 56,
GAP109-01 24, GAP52-08 29 - all read-only fixtures on tmp_path / synthetic
frames; none of them touch the edges below):
  * benjamini_hochberg: a NaN p-value poisons EVERY adjusted p to NaN while
    the reject flags stay per-rank (0.04 is correctly not rejected at rank 2),
    and alpha 0 / 1 boundaries (p == 0 rejected at alpha 0; p == 1.5 not at
    alpha 1). No existing suite passes NaN or out-of-range p-values.
  * normalize_fill_frame: the 'filled' coercion is astype(bool) on the raw
    object column, so the strings "False"/"0" and a NaN all coerce to TRUE
    while numeric 0 is False - a silent fill-in for unparsed text. Missing
    optional columns are NaN and extra columns are preserved (both pinned).
  * subband_bands: the default 70-75/75-80/80-85 bands are inclusive on both
    edges, so a 75c row is counted in TWO bands and 80c in two (sum 6 over
    4 priced rows); NaN prices and lo>hi bands are silently empty.
  * sweep_subbands_with_fdr: an empty frame gives three n=0 bands with p 1.0
    and boot None, no promotion, BH adjusted 1.0; a custom band list with an
    empty band mixes computed and placeholder bands correctly.
  * pass_criteria: lcb == inf PASSES the '> 0' guard (non-finite hole) while
    NaN fails; the drawdown guard compares max_dd_pct <= abs(last tier) with
    NO abs() on the measured value, so a NEGATIVE drawdown of -10.01% passes
    the -10% hard stop (and a custom (-1,-2) tier set lets -3% through),
    while +10.01% correctly fails. dd_tiers=[] falls back to 10.0.
    NaN/None markouts and NaN expiry markout fail.
  * stationary_block_bootstrap: n_boot=0 raises IndexError (np.percentile on
    an empty array) instead of returning NaN; n=1 and constant series give
    zero-width CIs with std 0.0; NaN values propagate to mean/lcb/ucb/std but
    the fraction fields silently report 0.0; mean_block is clamped to >= 1
    (0/negative) but not above n.
  * _block_index_matrix / stationary_block_indices: degenerate n=1 (all-zero
    index matrix) and n=0 (empty (m,0) matrix / shape (0,) int64) are untested
    helpers; geometric_block_lengths floors mean_block at 1.0 (0/-3/0.5 all
    produce length 1) while mean 3 recovers ~3.0.
  * trade_level_statistics: a bucket whose rows are all filled=False or have
    NaN pnl yields the zero-equity stub with NO ev_cents_per_contract /
    markout keys at all (it takes the filled.empty early branch).
  * bootstrap_ev_lcb: no usable filled rows returns n=0 with NaN EV/LCB and
    NO "boot" key (unlike the success path).
  * write_fill_partition: an empty frame is a no-op returning [] and writing
    nothing; read_fill_partitions on a missing root / unknown venue / unknown
    timeframe returns a zero-row frame with the canonical columns.
  * load_capture_slices: a missing glob returns an empty frame, a missing path
    in a LIST raises FileNotFoundError, a bad JSON line raises JSONDecodeError,
    and non-fill record_type lines (uppercase "FILL" included) are filtered.
  * evaluate_bucket: an empty frame gives stats {} and a zero-n bootstrap with
    NO-GO; a bucket absent from the data also gives stats {} and NO-GO; a
    small frame with OVERRIDDEN floors (5 fills / 3 expiries, n_boot 200)
    reaches GO with empty reasons, which the default-floor passes never do.

DRY-only: pure fixtures on tmp_path, synthetic frames, no live network, keys,
services or production edits. ASCII-only, compile-clean.
"""

from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from tools import stat_significance_gate as ssg


def _row(**kw):
    """One canonical honest-fill row with every optional column present."""
    base = dict(
        venue="kalshi", ticker="KXBTC15M-ABC", timeframe="15m", side="YES",
        entry_price_cents=50.0, filled=True, pnl_cents=5.0, outcome=1.0,
        markout_1s_cents=1.0, markout_5s_cents=2.0, markout_30s_cents=3.0,
        markout_60s_cents=4.0, sweep_or_noise="sweep", window_id="w1",
        contracts=1.0, fee_cents=0.0,
    )
    base.update(kw)
    return base


def _gate_open():
    return {"global": {"blocked": False, "reasons": []}}


# --- benjamini_hochberg: NaN poisoning and alpha boundaries ----------------


def test_benjamini_hochberg_nan_poisons_adjusted_and_keeps_rank_flags():
    res = ssg.benjamini_hochberg([0.01, float("nan"), 1.5, 0.04], 0.05)
    assert res["n_tests"] == 4
    # the NaN sits at the last rank, so the running minimum poisons all adjusted p
    assert np.isnan(res["p_adjusted"]).all()
    # reject stays per-rank: 0.01 passes rank 1, 0.04 misses rank-2 threshold 0.025
    np.testing.assert_array_equal(
        res["reject"], np.array([True, False, False, False]))


def test_benjamini_hochberg_alpha_zero_and_one_boundaries():
    zero = ssg.benjamini_hochberg([0.0, 0.01, 0.04], 0.0)
    np.testing.assert_array_equal(zero["reject"], np.array([True, False, False]))
    np.testing.assert_allclose(zero["p_adjusted"], [0.0, 0.015, 0.04])

    one = ssg.benjamini_hochberg([0.0, 0.5, 1.5], 1.0)
    np.testing.assert_array_equal(one["reject"], np.array([True, True, False]))
    np.testing.assert_allclose(one["p_adjusted"], [0.0, 0.75, 1.0])


# --- normalize_fill_frame: filled string coercion and defaults -------------


def test_normalize_fill_frame_filled_strings_are_truthy_and_defaults_fill_nan():
    minimal = dict(
        venue="kalshi", ticker="KXBTC15M-A", timeframe="15m", side="YES",
        entry_price_cents=50.0, filled=False, pnl_cents=float("nan"),
        outcome=float("nan"), sweep_or_noise="noise", window_id="w",
    )
    df = ssg.normalize_fill_frame(pd.DataFrame([minimal, minimal]))
    assert len(df) == 2
    assert df["filled"].tolist() == [False, False]
    # optional columns are created with NaN defaults, not dropped
    for col in ("contracts", "fee_cents", "entry_ts", "queue_ahead_initial"):
        assert col in df.columns
        assert df[col].isna().all()
    # unknown non-schema columns survive verbatim
    extra_row = dict(minimal)
    extra_row["micro_markout_1s_cents"] = 7.0
    extra = ssg.normalize_fill_frame(pd.DataFrame([extra_row]))
    assert "micro_markout_1s_cents" in extra.columns
    assert extra["micro_markout_1s_cents"].tolist() == [7.0]
    # a plain iterable of mappings is accepted
    as_list = ssg.normalize_fill_frame([minimal])
    assert len(as_list) == 1 and as_list["filled"].tolist() == [False]

    # the coercion is astype(bool) on the raw object column: text/NaN are truthy
    for value in ("False", "0", "true", float("nan")):
        out = ssg.normalize_fill_frame(pd.DataFrame([dict(minimal, filled=value)]))
        assert bool(out["filled"].iloc[0]) is True, repr(value)
    zero = ssg.normalize_fill_frame(pd.DataFrame([dict(minimal, filled=0)]))
    assert bool(zero["filled"].iloc[0]) is False


# --- subband_bands: inclusive both edges double-count ----------------------


def test_subband_bands_default_boundaries_double_count_and_nan_excluded():
    prices = [70.0, 75.0, 80.0, 85.0, 85.1, float("nan"), 69.9]
    df = pd.DataFrame([dict(filled=True, pnl_cents=1.0,
                           entry_price_cents=p) for p in prices])
    bands = ssg.subband_bands(df)
    assert [label for label, _ in bands] == ["70-75c", "75-80c", "80-85c"]
    counts = [len(sub) for _, sub in bands]
    assert counts == [2, 2, 2]
    # 75c and 80c belong to two bands: 6 memberships over 4 priced rows
    assert sum(counts) == 6
    assert {round(r.entry_price_cents, 3) for r in bands[0][1].itertuples()} == {
        70.0, 75.0}
    assert {round(r.entry_price_cents, 3) for r in bands[1][1].itertuples()} == {
        75.0, 80.0}
    assert {round(r.entry_price_cents, 3) for r in bands[2][1].itertuples()} == {
        80.0, 85.0}

    # a reversed band is silently empty, and an empty frame gives three empty bands
    assert len(ssg.subband_bands(df, [(80, 70)])[0][1]) == 0
    empty = ssg.subband_bands(
        pd.DataFrame(columns=["filled", "pnl_cents", "entry_price_cents"]))
    assert [len(sub) for _, sub in empty] == [0, 0, 0]


# --- sweep_subbands_with_fdr: empty frames and mixed placeholder bands ----


def test_sweep_subbands_empty_frame_no_promotion_placeholder_bands():
    res = ssg.sweep_subbands_with_fdr(
        pd.DataFrame(columns=ssg.REQUIRED_FILL_COLUMNS), n_boot=50)
    assert res["n_promotable"] == 0
    assert res["surviving_bands"] == []
    assert len(res["bands"]) == 3
    for band in res["bands"]:
        assert band["n"] == 0
        assert band["p_value"] == 1.0
        assert band["boot"] is None
        assert band["promotable"] is False
        assert band["ev_cents_per_contract"] is None
    assert res["bh"]["n_tests"] == 3
    np.testing.assert_array_equal(res["bh"]["p_adjusted"], np.array([1.0, 1.0, 1.0]))
    np.testing.assert_array_equal(res["bh"]["reject"], np.array([False, False, False]))


def test_sweep_subbands_mixed_computed_and_empty_band():
    rows = [
        _row(entry_price_cents=72.0, window_id="a"),
        _row(entry_price_cents=72.0, window_id="b"),
    ]
    res = ssg.sweep_subbands_with_fdr(
        pd.DataFrame(rows), bands=[(70, 75), (90, 95)], n_boot=100, seed=1)
    first, second = res["bands"]
    assert first["band"] == "70-75c" and first["n"] == 2
    assert first["p_value"] == pytest.approx(0.009900990099009901)
    assert first["promotable"] is True
    assert second["band"] == "90-95c" and second["n"] == 0
    assert second["p_value"] == 1.0
    assert second["boot"] is None
    assert second["promotable"] is False
    assert res["n_promotable"] == 1
    assert res["surviving_bands"] == ["70-75c"]


# --- pass_criteria: inf-lcb hole, negative-drawdown hole, tier fallback ----


def test_pass_criteria_infinite_lcb_passes_but_nan_fails():
    ok = ssg.pass_criteria({}, _gate_open(), float("inf"), 1.0, 1.0, 0.0)
    assert ok["verdict"] == "GO" and ok["reasons"] == []
    assert all(c["pass"] for c in ok["checks"])

    bad = ssg.pass_criteria({}, _gate_open(), float("nan"), 1.0, 1.0, 0.0)
    assert bad["verdict"] == "NO-GO"
    assert any(c["name"] == "lcb95_positive" and not c["pass"]
               for c in bad["checks"])
    assert any("LCB95 = nan" in reason for reason in bad["reasons"])


def test_pass_criteria_negative_drawdown_bypasses_shield_while_positive_fails():
    # the guard is max_dd_pct <= abs(last tier) with no abs() on the measurement
    assert (ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, -10.01)
            ["verdict"] == "GO")
    assert (ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, 10.01)
            ["verdict"] == "NO-GO")
    # same sign hole with a custom (-1,-2) tier set
    assert (ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, -3.0,
                             dd_tiers=(-1.0, -2.0))["verdict"] == "GO")
    assert (ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, 3.0,
                             dd_tiers=(-1.0, -2.0))["verdict"] == "NO-GO")
    detail = next(c["detail"] for c in ssg.pass_criteria(
        {}, _gate_open(), 1.0, 1.0, 1.0, -10.01)["checks"]
        if c["name"] == "drawdown_within_shield")
    assert "hard stop at -10%" in detail


def test_pass_criteria_empty_dd_tiers_falls_back_to_ten_percent():
    assert (ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, -10.0,
                             dd_tiers=[])["verdict"] == "GO")
    assert (ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, 10.01,
                             dd_tiers=[])["verdict"] == "NO-GO")


def test_pass_criteria_nan_or_none_markouts_and_expiry_fail():
    for kwargs in (
        dict(markout_30s_cents=float("nan")),
        dict(markout_30s_cents=None),
        dict(expiry_markout_cents=float("nan")),
        dict(expiry_markout_cents=None),
    ):
        res = ssg.pass_criteria(
            {}, _gate_open(), 1.0,
            kwargs.get("markout_30s_cents", 1.0),
            kwargs.get("expiry_markout_cents", 1.0), 0.0)
        assert res["verdict"] == "NO-GO"
        failed = {c["name"] for c in res["checks"] if not c["pass"]}
        assert failed & {"markout_30s_positive", "expiry_markout_positive"}
    assert ssg.pass_criteria({}, _gate_open(), 1.0, 1.0, 1.0, 0.0)["verdict"] == "GO"


# --- stationary_block_bootstrap: n_boot 0, zero width, NaN, mean_block ----


def test_stationary_block_bootstrap_n_boot_zero_raises_index_error():
    with pytest.raises(IndexError):
        ssg.stationary_block_bootstrap([1.0, 2.0, 3.0], n_boot=0, seed=1)


def test_stationary_block_bootstrap_single_value_and_constant_series_zero_width():
    one = ssg.stationary_block_bootstrap([7.5], n_boot=50, seed=1)
    assert one["n"] == 1 and one["lcb95"] == 7.5 and one["ucb95"] == 7.5
    assert one["std"] == 0.0
    assert one["frac_below_zero"] == 0.0 and one["frac_nonpositive"] == 0.0

    pos = ssg.stationary_block_bootstrap([3.0] * 20, n_boot=100, seed=1)
    assert pos["lcb95"] == 3.0 and pos["ucb95"] == 3.0 and pos["std"] == 0.0
    assert pos["frac_below_zero"] == 0.0 and pos["frac_nonpositive"] == 0.0

    neg = ssg.stationary_block_bootstrap([-3.0] * 20, n_boot=100, seed=1)
    assert neg["lcb95"] == -3.0 and neg["std"] == 0.0
    assert neg["frac_below_zero"] == 1.0 and neg["frac_nonpositive"] == 1.0


def test_stationary_block_bootstrap_nan_values_propagate_but_fractions_report_zero():
    res = ssg.stationary_block_bootstrap(
        [1.0, float("nan"), 3.0], n_boot=50, seed=1)
    assert res["n"] == 3 and res["n_boot"] == 50
    assert math.isnan(res["mean"]) and math.isnan(res["lcb95"])
    assert math.isnan(res["ucb95"]) and math.isnan(res["std"])
    # silent: the NaN fractions come back 0.0, not NaN
    assert res["frac_below_zero"] == 0.0
    assert res["frac_nonpositive"] == 0.0


def test_stationary_block_bootstrap_mean_block_clamped_to_one_not_above_n():
    base = [1.0, 2.0, 3.0, 4.0, 5.0]
    zero = ssg.stationary_block_bootstrap(
        base, n_boot=50, mean_block=0, seed=1)
    negative = ssg.stationary_block_bootstrap(
        base, n_boot=50, mean_block=-2, seed=1)
    huge = ssg.stationary_block_bootstrap(
        base, n_boot=50, mean_block=100, seed=1)
    assert zero["mean_block"] == 1.0
    assert negative["mean_block"] == 1.0
    assert huge["mean_block"] == 100.0
    assert all(np.isfinite([zero["lcb95"], negative["lcb95"], huge["lcb95"]]))


# --- _block_index_matrix / stationary_block_indices degenerate shapes ------


def test_block_index_matrix_degenerate_n_one_and_n_zero():
    m = ssg._block_index_matrix(1, 5, 1, np.random.default_rng(0))
    assert m.shape == (5, 1)
    assert (m == 0).all()

    empty = ssg._block_index_matrix(0, 3, 1, np.random.default_rng(0))
    assert empty.shape == (3, 0)

    one = ssg.stationary_block_indices(0, 1, np.random.default_rng(0))
    assert one.shape == (0,) and one.dtype == np.int64

    iid = ssg.stationary_block_indices(5, 1, np.random.default_rng(0))
    assert iid.shape == (5,)
    assert iid.min() >= 0 and iid.max() < 5


def test_geometric_block_lengths_floors_mean_at_one():
    for mean_block in (0.0, -3.0, 0.5):
        lengths = ssg.geometric_block_lengths(
            mean_block, 200, np.random.default_rng(0))
        assert lengths.shape == (200,)
        assert (lengths == 1).all()
    large = ssg.geometric_block_lengths(3.0, 2000, np.random.default_rng(0))
    assert abs(float(large.mean()) - 3.0) < 0.3


# --- trade_level_statistics / bootstrap_ev_lcb: no usable filled rows ------


def test_trade_level_statistics_no_usable_pnl_returns_stub_without_ev_keys():
    df = pd.DataFrame([
        _row(pnl_cents=float("nan")),
        _row(filled=False, pnl_cents=9.0),
    ])
    m = ssg.trade_level_statistics(df)["kalshi|15m"]
    assert m["n_trades"] == 0
    assert math.isnan(m["mean_net_pnl_cents"])
    assert m["sharpe"] == 0.0 and m["calmar"] == 0.0
    assert m["max_dd_pct"] == 0.0 and m["total_return_pct"] == 0.0
    assert m["final_equity"] == 1.0 and m["win_rate_pct"] == 0.0
    # the filled.empty early branch emits no EV/markout keys at all
    assert "ev_cents_per_contract" not in m
    assert "mean_markout_30s_cents" not in m


def test_bootstrap_ev_lcb_no_filled_rows_nan_without_boot_key():
    res = ssg.bootstrap_ev_lcb(
        pd.DataFrame([_row(filled=False, pnl_cents=9.0)]), n_boot=50)
    assert res["n"] == 0
    assert math.isnan(res["ev_cents_per_contract"])
    assert math.isnan(res["lcb95_cents_per_contract"])
    assert "boot" not in res


# --- write/read partitions: empty no-op and missing root --------------------


def test_write_fill_partition_empty_noop_and_read_missing_root_empty(tmp_path):
    empty = pd.DataFrame(columns=ssg.REQUIRED_FILL_COLUMNS)
    assert ssg.write_fill_partition(empty, root=tmp_path) == []
    assert list(tmp_path.iterdir()) == []

    missing = ssg.read_fill_partitions(root=tmp_path / "nope")
    assert len(missing) == 0
    # normalize adds the optional contracts/fee/ts columns, so required is a subset
    assert set(ssg.REQUIRED_FILL_COLUMNS) <= set(missing.columns)
    assert len(ssg.read_fill_partitions(root=tmp_path, venue="kalshi")) == 0
    assert len(ssg.read_fill_partitions(root=tmp_path, timeframe="7d")) == 0


# --- load_capture_slices: missing glob/list, bad JSON, record_type filter ---


def test_load_capture_slices_missing_glob_empty_missing_list_raises(tmp_path):
    assert len(ssg.load_capture_slices(str(tmp_path / "nope*.jsonl"))) == 0
    with pytest.raises(FileNotFoundError):
        ssg.load_capture_slices([str(tmp_path / "missing.jsonl")])


def test_load_capture_slices_bad_json_raises_and_metadata_lines_skipped(tmp_path):
    good_line = json.dumps(_row(window_id="w1"))
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"record_type":"meta","x":1}\n\n' + good_line + "\nnot json\n")
    with pytest.raises(json.JSONDecodeError):
        ssg.load_capture_slices(str(bad))

    good = tmp_path / "good.jsonl"
    good.write_text('{"record_type":"METADATA"}\n' + good_line + "\n")
    df = ssg.load_capture_slices(str(good))
    assert len(df) == 1
    assert df["venue"].tolist() == ["kalshi"]
    assert df["window_id"].tolist() == ["w1"]

    # an explicit non-fill record_type is skipped even when it looks like data
    mixed = tmp_path / "mixed.jsonl"
    mixed.write_text(
        json.dumps(dict(_row(window_id="w1"), record_type="settlement")) + "\n"
        + good_line + "\n")
    df2 = ssg.load_capture_slices(str(mixed))
    assert len(df2) == 1 and df2["window_id"].tolist() == ["w1"]


# --- evaluate_bucket: empty/missing buckets and a low-floor GO --------------


def test_evaluate_bucket_empty_and_missing_bucket_no_go_with_zero_bootstrap():
    empty = ssg.evaluate_bucket(
        pd.DataFrame(columns=ssg.REQUIRED_FILL_COLUMNS), "kalshi", "15m",
        n_boot=100)
    assert empty["bucket"] == "kalshi|15m"
    assert empty["stats"] == {}
    assert empty["bootstrap"]["n"] == 0
    assert math.isnan(empty["bootstrap"]["ev_cents_per_contract"])
    assert empty["criteria"]["verdict"] == "NO-GO"
    assert any("sample_floor" in reason
               for reason in empty["criteria"]["reasons"])

    rows = [_row(window_id=f"w{w}", entry_price_cents=50.0 + j, pnl_cents=5.0,
                outcome=1.0, markout_30s_cents=2.0)
            for w in range(5) for j in range(2)]
    missing = ssg.evaluate_bucket(
        pd.DataFrame(rows), "kalshi", "5m", n_boot=100, min_fills=5,
        min_expiries=3)
    assert missing["bucket"] == "kalshi|5m"
    assert missing["stats"] == {}
    assert missing["criteria"]["verdict"] == "NO-GO"


def test_evaluate_bucket_small_frame_goes_with_overridden_floors():
    rows = [_row(window_id=f"w{w}", entry_price_cents=50.0 + j, pnl_cents=5.0,
                outcome=1.0, markout_30s_cents=2.0)
            for w in range(5) for j in range(2)]
    res = ssg.evaluate_bucket(
        pd.DataFrame(rows), "kalshi", "15m", n_boot=200, mean_block=2,
        min_fills=5, min_expiries=3)
    assert res["criteria"]["verdict"] == "GO"
    assert res["criteria"]["reasons"] == []
    assert res["bootstrap"]["n"] == 10
    assert res["stats"]["n_trades"] == 10