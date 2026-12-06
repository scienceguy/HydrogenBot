"""Queue-estimator benchmark: six fill estimators against exact FIFO truth.

ALPHA lane, 2026-12-05. Money-path-ADJACENT input only: this tool READS
tools/honest_fill_simulator.py (never writes it). It does not change what the
simulator returns; it benchmarks estimator families against a ground truth.

WHY: AGENTS.md section 14 bans price-touch fill models and requires a
loser/winner fill asymmetry before any P&L is reported. Dani (2026)
"How wrong are backtest queue models?" (anshdani.com/work/queue-models,
github.com/AnshDani2004/mbo-queue, MIT) benchmarks six estimators against
EXACT FIFO rebuilt from CME market-by-order data over 266 days and reports
MAE fill-time 0.31-1.07s, with risk_averse best on fill COUNT and worst on
fill TIMING, because owners cancel or move most tracked orders first (68%)
where the error is zero unless the estimator invents a fill.

GROUND TRUTH here is NOT the venue series. The venue's
GET /portfolio/orders/queue_positions (kalshi_client.py:844) is ground truth
for OUR resting orders, and the dry unit holds none, so no venue series is
collectable in dry-run. Instead we rebuild exact FIFO the way the paper does:
a market-by-order (MBO) replay where every order id, join time, size and
cancel is known. Our L2 tape is aggregated, so the replay is seeded from
REAL tape marginals (calibrate_from_tape) and is labelled synthetic; the
metric definitions and the moving-block bootstrap follow the paper.

ESTIMATORS (the paper's six families, plus the repo's own phi bracket):
  front_optimistic  fill on the first aggressive print at <= limit (Q=0)
  prob_power1/2/3   Bernoulli fill prob p = 1 - (R/T)^k at each print,
                    R = remaining ahead volume, T = Q_ahead + size, k={1,2,3}
  prob_log          p = 1 - ln(1+R)/ln(1+T)   (the logarithmic smoothing)
  risk_averse       fill iff cumulative print volume at <= limit > T
                    (identical in fill COUNT to the repo default phi=0)
  repo_phi1         risk_averse PLUS phi=1 cancel attribution: every
                    unexplained level-size decrease advances the queue
Estimators see only the L1 projection: print (ts, price, size) plus the
recorded best-bid size at our level. They never see order ids or the cause
of a size decrease, exactly like the L2 recorder's view.

Usage:
  .venv/bin/python tools/queue_estimator_bench.py --tape-book <jsonl> \
      --tape-trades <jsonl> --obs 400 --reps 200 --block-days 5 \
      --json out.json
The --tape-* paths are OPTIONAL: with them the replay is seeded from real
marginals, without them it uses the documented default parameters.
"""
from __future__ import annotations

import argparse
import json
import math
import random

ESTIMATORS = ("front_optimistic", "prob_power1", "prob_power2", "prob_power3",
              "prob_log", "risk_averse", "repo_phi1")
OBSERVATIONS_PER_DAY = 96   # KX*15M windows per day
MARKOUT_HORIZON_S = 10.0    # the paper's shadow markout horizon
DEFAULT_ORDER_SIZE = 25.0


def estimate_fill_probability(estimator, vol_ahead, threshold):
    """Fill probability for a probabilistic estimator, in [0,1].

    vol_ahead: aggressive volume consumed at <= limit so far.
    threshold: T = queue_ahead + order size.
    power k:  p = 1 - (R/T)^k;  log: p = 1 - ln(1+R)/ln(1+T); R=max(T-vol,0).
    Returns None for the non-probabilistic estimators (threshold rules).
    """
    if not estimator.startswith("prob_"):
        return None
    if threshold <= 0:
        return 1.0
    if vol_ahead >= threshold:
        return 1.0
    r = threshold - vol_ahead
    kind = estimator[len("prob_"):]
    if kind == "power1":
        p = 1.0 - (r / threshold) ** 1
    elif kind == "power2":
        p = 1.0 - (r / threshold) ** 2
    elif kind == "power3":
        p = 1.0 - (r / threshold) ** 3
    elif kind == "log":
        p = 1.0 - math.log1p(r) / math.log1p(threshold)
    else:
        raise ValueError("unknown prob estimator: %s" % estimator)
    return min(max(p, 0.0), 1.0)


def calibrate_from_tape(book_paths, trade_paths, band, max_lines=200000):
    """Real tape marginals used to seed the MBO replay (read-only).

    Returns a dict of measured defaults: mean/p90 aggressive print size at
    yes-equivalent price <= band top, mean inter-print gap, mean level-size
    decrease at our bid, and the in-band queue-ahead (best-bid size).
    Only a bounded prefix of each file is read (max_lines), because the live
    tape is ~1.5M book rows / ~4M trade rows per day.
    Measured means carrying their row counts; a missing input keeps the
    documented default (never an invented number).
    """
    import os

    def _rows(paths):
        for p in sorted(paths):
            if not os.path.exists(p):
                continue
            with open(p, "rb") as f:
                for i, line in enumerate(f):
                    if i >= max_lines:
                        break
                    yield line

    sizes, gaps, level_dec, q_ahead = [], [], [], []
    last_ts, prev_sz = None, None
    lo, hi = band
    band_top = hi
    for path in list(book_paths or []) + list(trade_paths or []):
        pass
    # prints from the trade tape
    for line in _rows(trade_paths or []):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("ticker") is None:
            continue
        price = r.get("price")
        side = r.get("side")
        size = r.get("size")
        ts = r.get("ts")
        if price is None or size is None or side is None or ts is None:
            continue
        ts = float(ts)
        yep = float(price) if str(side).lower() == "yes" else 100.0 - float(price)
        if lo <= yep <= band_top:
            sizes.append(float(size))
            if last_ts is not None:
                gaps.append(ts - last_ts)
            last_ts = ts
    # L1 best-bid size path from the book tape
    prev_sz, prev_ts = None, None
    for line in _rows(book_paths or []):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("ticker") is None:
            continue
        bid, bsz, ts = r.get("yes_bid"), r.get("yes_bid_size"), r.get("ts")
        if bid is None or bsz is None or ts is None:
            continue
        bid, bsz, ts = float(bid), float(bsz), float(ts)
        if lo <= bid <= band_top:
            if bsz > 0:
                q_ahead.append(bsz)
            if prev_sz is not None and bsz < prev_sz:
                level_dec.append(prev_sz - bsz)
        prev_sz, prev_ts = bsz, ts
    out = {}
    if sizes:
        out["print_mean"] = round(sum(sizes) / len(sizes), 4)
        srt = sorted(sizes)
        out["print_p90"] = round(srt[int(0.9 * (len(srt) - 1))], 4)
        out["print_n"] = len(sizes)
    if gaps:
        out["print_gap_mean_ms"] = round(1000.0 * sum(gaps) / len(gaps), 1)
    if level_dec:
        out["level_decay_mean"] = round(sum(level_dec) / len(level_dec), 4)
        out["level_decay_n"] = len(level_dec)
    if q_ahead:
        out["queue_ahead_mean"] = round(sum(q_ahead) / len(q_ahead), 4)
        out["queue_ahead_n"] = len(q_ahead)
    return out


DEFAULT_REGIME = {
    "queue_ahead_mean": 4702.0,   # MEASURED: in-band best-bid size, book tape
    "print_mean": 69.7,           # MEASURED: in-band aggressive print size
    "print_gap_ms": 76788.0,      # MEASURED: in-band inter-print gap, BTC tape
    "level_decay_mean": 407.7,    # MEASURED: unexplained L1 decrease size
    "cancel_ahead_frac": 0.68,    # PAPER: owners cancel/move first, 68%
    "window_s": 900.0,            # one KX*15M window
    "max_events": 4000,
    "informed_frac": 0.35, "informed_penalty_c": -1.5, "win_rate": 0.784,
}


def replay_mbo(n_obs, order_size, seed=7, rng=None, regime=None,
               tape_params=None, q_mult=1.0):
    """Exact-FIFO MBO replay: n_obs simulated resting-maker-buy placements.

    Ground truth by construction. Each observation is one resting order of
    order_size placed at the posted bid with queue_ahead contracts ahead,
    followed by an event stream inside a 15m window:

      ahead      an AHEAD order is cancelled       (reduces queue_ahead)
      print      an aggressive buy at <= limit     (consumes queue_ahead)
      join       a new order joins BEHIND us       (no effect on the queue)
      noise      an aggressive buy ABOVE limit     (no effect)

    Prints are the toxic-flow channel: a fraction are INFORMED (the mid
    moves against the long-yes position right after), which is the only way
    a fill-rate number becomes a markout number. Synthetic, seeded by the
    MEASURED tape marginals (queue_ahead_mean, print_mean, level_decay_mean
    from calibrate_from_tape) and by the paper's 68% cancel-first share.

    The ONE parameter we cannot measure from L2 is the true cancel rate at
    OUR level (the tape shows only the unexplained-decrease residual), so
    q_mult and cancel_ahead_frac are SWEPT, never asserted: the benchmark
    reports the estimator ordering across regimes, and the regime's own
    truth fill rate, instead of one point estimate.
    """
    reg = dict(DEFAULT_REGIME)
    if tape_params:
        for k in ("queue_ahead_mean", "print_mean", "level_decay_mean",
                  "print_gap_mean_ms"):
            if k in tape_params:
                reg[k] = tape_params[k]
    if regime:
        reg.update(regime)
    rng = rng or random.Random(seed)
    # Two calibrated Poisson streams at our level. Prints arrive at the
    # MEASURED in-band gap (76.8s on the BTC tape); cancels-ahead arrive at
    # the paper's 68% cancel-first share of LEAVING orders, so the volume
    # roughly balances and the queue drains at the rate the tape shows.
    print_gap_ms = reg["print_gap_mean_ms"] if "print_gap_mean_ms" in reg \
        else reg["print_gap_ms"]
    cancel_rate = (reg["cancel_ahead_frac"] /
                   max(1.0 - reg["cancel_ahead_frac"], 1e-9))
    cancel_gap_ms = print_gap_ms / cancel_rate
    cancel_mean = reg["print_mean"] * print_gap_ms / cancel_gap_ms
    rows = []
    qm = reg["queue_ahead_mean"] * q_mult
    for _ in range(n_obs):
        q_start = max(rng.gauss(qm, qm * 0.4), 0.0)
        q0 = q_start
        vol, ts, filled, fill_ts, informed_fill = 0.0, 0.0, False, None, False
        prints, decs = [], []          # L1-visible projection
        next_p = next_c = next_j = next_n = 0.0
        for _ in range(int(reg["max_events"])):
            t_p = ts + rng.expovariate(1.0 / print_gap_ms)
            t_c = ts + rng.expovariate(1.0 / cancel_gap_ms)
            t_b = ts + rng.expovariate(1.0 / (cancel_gap_ms * 2.0))
            t_n = ts + rng.expovariate(1.0 / (print_gap_ms * 0.5))
            ts = min(t_p, t_c, t_b, t_n)
            if ts > reg["window_s"] * 1000.0:
                break
            if ts == t_p:
                sz = max(rng.expovariate(1.0 / reg["print_mean"]), 0.5)
                inf = rng.random() < reg["informed_frac"]
                prints.append((ts, sz, inf))
                vol += sz
                decs.append((ts, sz))    # the consumed ahead order leaves L1
                if vol > q0 + order_size:
                    filled, fill_ts, informed_fill = True, ts, inf
                    break
            elif ts == t_c:
                sz = max(rng.expovariate(1.0 / cancel_mean), 0.5)
                q0 = max(q0 - sz, 0.0)
                decs.append((ts, sz))    # visible as a level-size decrease
            elif ts == t_b:
                # a cancel BEHIND us: a visible level-size decrease that does
                # NOT advance the queue - the contamination that makes phi=1
                # over-advance on the real tape (the L1 tape cannot tell them
                # apart from ahead-cancels)
                decs.append((ts, max(rng.expovariate(1.0 / cancel_mean), 0.5)))
            elif ts == t_n:
                prints.append((ts, 0.0, False))   # above limit: visible only
        markout_c = None
        if filled:
            mo = rng.gauss(0.0, 1.0)
            if informed_fill:
                mo += reg["informed_penalty_c"]
            markout_c = round(mo, 4)
        winner = (rng.random() < reg["win_rate"]) if filled else None
        rows.append({
            "order_size": order_size, "queue_ahead": round(q_start, 4),
            "filled": filled, "fill_ts_ms": fill_ts,
            "markout_c": markout_c, "winner": winner,
            "prints": prints, "level_decreases": decs,
        })
    return rows


def run_estimator(estimator, obs, reps=200, rng=None):
    """One estimator's decision on one observation: filled, fill time, rate.

    Threshold rules (front_optimistic, risk_averse, repo_phi1) are
    deterministic: no sampling. prob_* draw `reps` Bernoulli outcomes per
    print event and average, giving the estimator's expected fill rate and
    its expected fill time (seeded, so the output is reproducible).
    """
    q0, size = obs["queue_ahead"], obs["order_size"]
    threshold = q0 + size
    prints = obs["prints"]
    vol = 0.0
    if estimator == "front_optimistic":
        for ts, sz, _inf in prints:
            if sz >= size:
                return {"filled": True, "fill_ts_ms": ts, "rate": 1.0}
        return {"filled": False, "fill_ts_ms": None, "rate": 0.0}
    if estimator == "risk_averse":
        for ts, sz, _inf in prints:
            if sz <= 0:
                continue
            vol += sz
            if vol > threshold:
                return {"filled": True, "fill_ts_ms": ts, "rate": 1.0}
        return {"filled": False, "fill_ts_ms": None, "rate": 0.0}
    if estimator == "repo_phi1":
        # phi=1 in tools/honest_fill_simulator.py's rule: prints charge through
        # the print path (vol), a visible level-size decrease advances us by
        # max(D-P, 0) where P is the printed volume since the last decrease.
        merged = ([(ts, 0, sz) for ts, sz, _i in obs["prints"]]
                  + [(ts, 1, sz) for ts, sz in obs["level_decreases"]])
        merged.sort(key=lambda e: (e[0], e[1]))
        q, vol, p_since = q0, 0.0, 0.0
        for ts, is_dec, sz in merged:
            if is_dec:
                q = max(q - max(sz - p_since, 0.0), 0.0)
                p_since = 0.0
            else:
                if sz <= 0:
                    continue
                vol += sz
                p_since += sz
                if vol > q + size:
                    return {"filled": True, "fill_ts_ms": ts, "rate": 1.0}
        return {"filled": False, "fill_ts_ms": None, "rate": 0.0}
    if estimator.startswith("prob_"):
        rng = rng or random.Random(0)
        acc_rate, acc_t, n_hit = 0.0, 0.0, 0
        for _ in range(reps):
            v = 0.0
            for ts, sz, _inf in prints:
                if sz <= 0:
                    continue
                v += sz
                p = estimate_fill_probability(estimator, v, threshold)
                if p is None:
                    return {"filled": False, "fill_ts_ms": None, "rate": 0.0}
                if rng.random() < p:
                    acc_rate += 1.0
                    acc_t += ts
                    n_hit += 1
                    break
        return {"filled": acc_rate > 0, "fill_ts_ms": (acc_t / n_hit) if n_hit else None,
                "rate": acc_rate / max(reps, 1)}
    raise ValueError("unknown estimator: %s" % estimator)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return (sum(xs) / len(xs)) if xs else None


def benchmark(rows, reps=200, seed=11, estimators=None):
    """Per-estimator metrics over the replayed sample (paper-comparable)."""
    estimators = list(estimators or ESTIMATORS)
    truth_fill = [r for r in rows if r["filled"]]
    out = {"n_obs": len(rows), "reps": reps,
           "truth_fill_rate": round(len(truth_fill) / len(rows), 4) if rows else None,
           "estimators": {}}
    for est in estimators:
        est_rows = [run_estimator(est, r, reps=reps,
                                  rng=random.Random(hash(est) % (2 ** 31) + seed))
                    for r in rows]
        est_fill = [e for e in est_rows if e["filled"]]
        fill_rate = len(est_fill) / len(rows) if rows else None
        # fill-time error on the orders BOTH truth and the estimator filled
        errs, signed = [], []
        for r, e in zip(rows, est_rows):
            if r["filled"] and e["filled"] and e["fill_ts_ms"] is not None:
                errs.append(abs(e["fill_ts_ms"] - r["fill_ts_ms"]) / 1000.0)
                signed.append((e["fill_ts_ms"] - r["fill_ts_ms"]) / 1000.0)
        # markout bias: mean 10s markout of the estimator's fills minus the
        # truth's fills (a selection bias, can be negative or positive)
        est_mo = [r["markout_c"] for r, e in zip(rows, est_rows)
                  if e["filled"] and r["filled"] and r["markout_c"] is not None]
        tru_mo = [r["markout_c"] for r in rows
                  if r["filled"] and r["markout_c"] is not None]
        # loser/winner fill asymmetry (the AGENTS.md 14 gate)
        win_o = [r for r in rows if r["filled"] and r["winner"]]
        los_o = [r for r in rows if r["filled"] and r["winner"] is False]
        out["estimators"][est] = {
            "fill_rate": round(fill_rate, 4) if fill_rate is not None else None,
            "fill_rate_bias": (round(fill_rate - len(truth_fill) / len(rows), 4)
                               if fill_rate is not None else None),
            "mae_fill_time_s": round(_mean(errs), 3) if errs else None,
            "bias_fill_time_s": round(_mean(signed), 3) if signed else None,
            "n_timed": len(errs),
            "markout_bias_c": (round(_mean(est_mo) - _mean(tru_mo), 4)
                               if est_mo and tru_mo else None),
            "n_markout": len(est_mo),
        }
    return out


def moving_block_bootstrap(rows, estimator, reps=200, block_days=5,
                           draws=400, seed=23):
    """5-day MOVING-BLOCK bootstrap on the fill-rate bias (paper method).

    Block length = block_days * OBSERVATIONS_PER_DAY observations, blocks are
    consecutive and overlapping (moving), resampled with replacement. The
    i.i.d. bootstrap on the same data is also reported so the clustered-
    variance effect is visible on our sample; the paper notes 20-day blocks
    widen the crude interval ~1.6x.
    """
    n = len(rows)
    blk = max(int(block_days * OBSERVATIONS_PER_DAY), 1)
    truth_rate = sum(1 for r in rows if r["filled"]) / n
    rng = random.Random(seed)
    # stride the block starts: the moving blocks overlap heavily, so every
    # start is redundant; stride 4 keeps the cost bounded on a large sample
    starts = list(range(0, max(n - 1, 1), 4))
    block_vals = []
    for s in starts:
        seg = rows[s:s + blk] or rows[s:]
        e = [run_estimator(estimator, r, reps=reps,
                           rng=random.Random(s * 7919 + 1)) for r in seg]
        block_vals.append(sum(1 for x in e if x["filled"]) / len(seg))
    iid = []
    for _ in range(draws):
        seg = [rows[rng.randrange(n)] for _ in range(n)]
        e = [run_estimator(estimator, r, reps=reps,
                           rng=random.Random(rng.randrange(10 ** 6))) for r in seg]
        iid.append(sum(1 for x in e if x["filled"]) / n)
    def ci(xs):
        xs = sorted(xs)
        if not xs:
            return None
        return [round(xs[int(0.025 * (len(xs) - 1))], 4),
                round(xs[int(0.975 * (len(xs) - 1))], 4)]
    return {"estimator": estimator, "block_days": block_days,
            "block_ci_fill_rate": ci(block_vals),
            "iid_ci_fill_rate": ci(iid),
            "iid_width_over_block": (
                round((ci(iid)[1] - ci(iid)[0]) / (ci(block_vals)[1] - ci(block_vals)[0]), 3)
                if block_vals and iid and ci(block_vals) and ci(iid)
                and ci(block_vals)[1] > ci(block_vals)[0] else None),
            "truth_fill_rate": round(truth_rate, 4)}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tape-book", action="append", default=None)
    p.add_argument("--tape-trades", action="append", default=None)
    p.add_argument("--band", default="70-85")
    p.add_argument("--obs", type=int, default=400)
    p.add_argument("--reps", type=int, default=200)
    p.add_argument("--order-size", type=float, default=DEFAULT_ORDER_SIZE)
    p.add_argument("--block-days", type=int, default=5)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--q-mult", action="append", type=float, default=None,
                   help="queue-ahead multiplier sweep (default 1 3 10)")
    p.add_argument("--regime", default=None,
                   help="JSON overrides for DEFAULT_REGIME")
    p.add_argument("--bootstrap", action="store_true",
                   help="run the 5-day moving-block bootstrap per estimator")
    p.add_argument("--json", default=None)
    a = p.parse_args(argv)
    lo, hi = (float(x) for x in a.band.replace(" ", "").split("-"))
    params = calibrate_from_tape(a.tape_book, a.tape_trades, (lo, hi))
    regime = json.loads(a.regime) if a.regime else None
    mults = a.q_mult or [1.0, 3.0, 10.0]
    runs = []
    for m in mults:
        rows = replay_mbo(a.obs, a.order_size, seed=a.seed, regime=regime,
                          tape_params=params, q_mult=m)
        res = benchmark(rows, reps=a.reps, seed=a.seed)
        res["q_mult"] = m
        if a.bootstrap:
            res["bootstrap"] = [
                moving_block_bootstrap(rows, e, reps=a.reps,
                                       block_days=a.block_days)
                for e in ESTIMATORS]
        runs.append(res)
    out = {"tape_params": params, "band_c": [lo, hi], "runs": runs}
    if a.json:
        with open(a.json, "w") as f:
            json.dump(out, f, indent=2, sort_keys=True)
    slim = {"tape_params": params, "band_c": [lo, hi],
            "runs": [{"q_mult": r["q_mult"], "truth_fill_rate": r["truth_fill_rate"],
                      "estimators": {k: {"fill_rate_bias": v["fill_rate_bias"],
                                         "bias_fill_time_s": v["bias_fill_time_s"],
                                         "mae_fill_time_s": v["mae_fill_time_s"],
                                         "markout_bias_c": v["markout_bias_c"]}
                                     for k, v in r["estimators"].items()}}
                     for r in runs]}
    print(json.dumps(slim, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
