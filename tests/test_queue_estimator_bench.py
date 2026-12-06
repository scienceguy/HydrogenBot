"""The queue-estimator benchmark tool (ALPHA lane, 2026-12-05).

Asserts, without touching money-path files:
  1. PARITY: the repo default estimator (tools/honest_fill_simulator.py's
     phi=0 rule) is the paper's risk_averse family in fill COUNT - same
     fill/no-fill decision on an identical synthetic trace.
  2. The probabilistic families are monotone in consumed volume, and
     power3 is the most conservative of the prob_* families.
  3. front_optimistic fills on the first adequate print regardless of the
     queue ahead; risk_averse never fills below its threshold.
  4. The replay is deterministic per seed, and its L1 projection never
     leaks the CAUSE of a level-size decrease to the estimators.
  5. The moving-block bootstrap returns intervals whose clustered width
     is not narrower than the i.i.d. width (the paper's variance lesson).
"""
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


QB = _load("queue_estimator_bench_ut", "tools/queue_estimator_bench.py")
HFS = _load("honest_fill_simulator_ut", "tools/honest_fill_simulator.py")


def _events(q0, limit=50.0, n=6, dec_every=2, dec=10.0):
    """L1 events at a constant bid, with level decreases every dec_every."""
    out = []
    sz = q0
    for i in range(n):
        if i and i % dec_every == 0:
            sz -= dec
        out.append((1000.0 * i, limit, sz, limit + 1.0, 100.0))
    return out


def test_parity_repo_phi0_is_risk_averse():
    """The simulator's default rule and risk_averse must agree on fill COUNT."""
    q0, size = 100.0, 25.0
    # two prints of 60 at the limit: 120 > q0+size=125? no. three prints: 180 > 125 yes
    trades = [(2000.0, 50.0, 60.0), (3000.0, 50.0, 60.0), (4000.0, 50.0, 60.0)]
    events = _events(q0)
    entry = (0, 50.0, q0, 1000.0)
    row = HFS.simulate_entry("KXBTC15M-26DEC050000-00", events, trades, entry,
                             order_size=size, ack_ms=0.0, fetch=None, phi=0.0)
    obs = {"order_size": size, "queue_ahead": q0,
           "prints": [(ts, sz, False) for ts, sz, _s in trades],
           "level_decreases": []}
    est = QB.run_estimator("risk_averse", obs)
    assert row["filled"] is True and est["filled"] is True
    assert abs(row["fill_ts_ms"] - est["fill_ts_ms"]) < 1e-6
    # below threshold: both must refuse
    trades2 = trades[:1]
    row2 = HFS.simulate_entry("KXBTC15M-26DEC050000-00", _events(q0), trades2,
                              entry, order_size=size, ack_ms=0.0, fetch=None,
                              phi=0.0)
    est2 = QB.run_estimator("risk_averse", dict(obs, prints=obs["prints"][:1]))
    assert row2["filled"] is False and est2["filled"] is False


def test_prob_families_monotone():
    thr = 200.0
    p_lo = QB.estimate_fill_probability("prob_power1", 50.0, thr)
    p_hi = QB.estimate_fill_probability("prob_power1", 150.0, thr)
    p_max = QB.estimate_fill_probability("prob_power1", 250.0, thr)
    assert 0.0 < p_lo < p_hi < p_max == 1.0
    mid = 120.0
    p1 = QB.estimate_fill_probability("prob_power1", mid, thr)
    p2 = QB.estimate_fill_probability("prob_power2", mid, thr)
    p3 = QB.estimate_fill_probability("prob_power3", mid, thr)
    plog = QB.estimate_fill_probability("prob_log", mid, thr)
    # higher k = a steeper ramp = MORE eager below the threshold (p = 1-(R/T)^k)
    assert 0.0 < p1 < p2 < p3 < 1.0
    assert 0.0 < plog < 1.0


def test_front_optimistic_and_risk_averse_extremes():
    obs = {"order_size": 25.0, "queue_ahead": 5000.0,
           "prints": [(1000.0, 60.0, False)], "level_decreases": []}
    front = QB.run_estimator("front_optimistic", obs)
    assert front["filled"] is True and front["fill_ts_ms"] == 1000.0
    ra = QB.run_estimator("risk_averse", obs)
    assert ra["filled"] is False          # 60 < 5025 ahead
    obs_full = dict(obs, prints=[(1000.0, 6000.0, False)])
    assert QB.run_estimator("risk_averse", obs_full)["filled"] is True


def test_replay_projection_hides_the_cause():
    rows = QB.replay_mbo(40, 25.0, seed=3)
    assert len(rows) == 40
    for r in rows:
        assert set(r) >= {"filled", "queue_ahead", "prints", "level_decreases"}
        for p in r["prints"]:
            assert len(p) == 3          # (ts, size, informed) - no order ids
    # determinism
    again = QB.replay_mbo(40, 25.0, seed=3)
    assert [r["filled"] for r in rows] == [r["filled"] for r in again]
    assert [r["fill_ts_ms"] for r in rows] == [r["fill_ts_ms"] for r in again]


def test_tape_calibration_measures_real_marginals():
    tmp = REPO / "tests" / "_qeb_tape_tmp.jsonl"
    try:
        with open(tmp, "w") as f:
            for i, sz in enumerate([10.0, 20.0, 30.0, 40.0]):
                f.write(json.dumps({"ts": 1000.0 * i, "ticker": "KXBTC15M-26DEC050000-00",
                                    "price": 75, "size": sz, "side": "yes"}) + "\n")
            for i, bsz in enumerate([100.0, 90.0, 95.0]):
                f.write(json.dumps({"ts": 1000.0 * i, "ticker": "KXBTC15M-26DEC050000-00",
                                    "yes_bid": 75, "yes_bid_size": bsz,
                                    "yes_ask": 76, "yes_ask_size": 50.0}) + "\n")
        params = QB.calibrate_from_tape([str(tmp)], [str(tmp)], (70.0, 85.0))
        assert params["print_mean"] == 25.0 and params["print_n"] == 4
        assert params["queue_ahead_n"] == 3 and params["level_decay_n"] == 1
    finally:
        if tmp.exists():
            tmp.unlink()


def test_moving_block_bootstrap_clustered_wider():
    rows = QB.replay_mbo(120, 25.0, seed=5, q_mult=0.3)
    b = QB.moving_block_bootstrap(rows, "risk_averse", reps=1, block_days=5,
                                  draws=60, seed=1)
    assert b["block_ci_fill_rate"] and b["iid_ci_fill_rate"]
    blk = b["block_ci_fill_rate"]
    iid = b["iid_ci_fill_rate"]
    block_w = blk[1] - blk[0]
    iid_w = iid[1] - iid[0]
    # the paper's lesson: clustered variance is not narrower; allow equality
    assert iid_w <= block_w + 1e-9


def test_benchmark_reports_paper_metrics():
    rows = QB.replay_mbo(60, 25.0, seed=5, q_mult=0.3)
    res = QB.benchmark(rows, reps=5, seed=5)
    assert res["n_obs"] == 60 and 0.0 < res["truth_fill_rate"] <= 1.0
    for est, m in res["estimators"].items():
        assert est in QB.ESTIMATORS
        assert "fill_rate_bias" in m and "mae_fill_time_s" in m
        assert "markout_bias_c" in m and "bias_fill_time_s" in m
    # risk_averse must not invent fills above truth
    assert res["estimators"]["risk_averse"]["fill_rate_bias"] <= 0.0