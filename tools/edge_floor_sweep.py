"""Sweep MODEL_MIN_EDGE_CENTS over the recorded gate tape and rank it.

The edge floor is evaluated NET of venue fees (signals.py: edge_cents(p, ask,
fee) = p*100 - ask - fee, then `edge < MODEL_MIN_EDGE_CENTS` rejects), so a
positive floor is a pure adverse-selection and model-noise buffer on top of a
fee-breakeven candidate.

Input is the gates tape (kalshi-gates.jsonl), one row per bracket evaluation
that reached the gates. `net_ev` is in DOLLARS per contract (q - entry/100 -
fee/100), so the edge in cents is net_ev * 100. The tape's `fee` column is the
maker fee for the series (0.0c on KXBTC15M/KXETH15M), so every reported PnL is
already after fees.

Usage:
    python3 tools/edge_floor_sweep.py [--tape PATH] [--contracts N]
        [--thresholds 0,1,1.5,2,2.5,3]

ONE row per candidate, 1 contract each unless --contracts is given, in tape
order. Drawdown is the running peak-to-trough of cumulative net Ev dollars.
Sharpe is per-candidate mean/std * sqrt(n) (no annualisation: the candidates
are event-driven, not time-sampled). Calmar is total / max drawdown.

TWO-STAGE MULTI-KNOB MODE (--stage 1 / --stage 2, operator directive 2026-12-05)
scores the named objective Score = Calmar_bound * ln(1 + N) under three hard
constraints: N >= 20, fee-net net PnL > 0, max drawdown <= 4% of bankroll.
Two conventions are reported because the tape has no realised settlement:
  * calmar  -- Net-EV-curve drawdown. ZERO by construction whenever every
    admitted row has positive net EV, so it cannot discriminate floors and
    constraint (3) passes vacuously.
  * calmar_bound -- Net-EV total / all-lose premium at risk, the honest
    worst-case drawdown of the same admitted set. Constraint (3) is priced
    against this.
The tape is MAKER-path only (gate reasons come from the maker guard chain,
shadow_mode=True on 255/256 rows), so the TAKER cohort of constraint (2) is
reported as unmeasurable here rather than assumed.

UNIT WARNING: MAKER_MOMENTUM_MIN_SLOPE is cents-per-minute of the CONTRACT BID
over 2 minutes; the directives specify bps-per-second of SPOT over 15 seconds.
Different quantity and window, NOT mechanically convertible, and the maker
slope is not recorded on the tape. The momentum knob is therefore swept as a
PERCENTILE of the recorded |momentum_velocity_1m| distribution (a per-minute
spot velocity), plus the gate-off case, and each percentile is also printed in
bps/s so the directive values can be compared with the measured spread.
"""

import argparse
import json
import math
import os
import sys

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)) + "/..")
import fees

DEFAULT_TAPE = "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"
DEFAULT_THRESHOLDS = [0.0, 1.0, 1.5, 2.0, 2.5, 3.0]
# Bankroll the 4% drawdown budget is measured against: the goal's recorded
# starting bankroll ($12.55). Not a live balance read.
DEFAULT_BANKROLL = 12.55
DEFAULT_DD_PCT = 0.04


def load_rows(path):
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            net_ev = row.get("net_ev")
            q = row.get("q")
            if net_ev is None or q is None:
                continue
            rows.append(row)
    return rows


def stats(rows, threshold_c, contracts):
    """Admission and PnL statistics for one edge floor, in tape order.

    A binary contract's realised PnL is +(1 - price - fee) on a win and
    -(price + fee) on a loss, so the two honest robustness numbers here are
    the model's own expectation (net_ev, already net of fees) and the
    all-lose adverse-selection cost the floor has to cover. Drawdown is the
    running peak-to-trough of cumulative net Ev dollars.
    """
    admitted = [r for r in rows if (r["net_ev"] * 100.0) >= threshold_c - 1e-9]
    if not admitted:
        return {"threshold_c": threshold_c, "admitted": 0,
                "net_pnl": 0.0, "all_lose_pnl": 0.0, "max_dd": 0.0,
                "sharpe": None, "calibration_gap": None}
    per = [r["net_ev"] * contracts for r in admitted]
    # breakeven_q is a FRACTION (0.94 means the contract must win 94% of the
    # time to break even at 94c), so a candidate settles as a model-predicted
    # winner when q >= breakeven_q.
    model_wr = sum(r["q"] for r in admitted) / len(admitted)
    need_wr = sum(r.get("breakeven_q") or 0.0 for r in admitted) / len(admitted)
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in per:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    mean = sum(per) / len(per)
    var = sum((p - mean) ** 2 for p in per) / len(per) if len(per) > 1 else 0.0
    sd = math.sqrt(var)
    all_lose = -sum((r["entry_price_cents"] / 100.0
                     + (r.get("fee") or 0.0)) * contracts for r in admitted)
    return {
        "threshold_c": threshold_c,
        "admitted": len(admitted),
        "model_wr": model_wr,
        "breakeven_wr_needed": need_wr,
        "calibration_gap": model_wr - need_wr,
        "net_pnl": cum,
        "all_lose_pnl": all_lose,
        "max_dd": max_dd,
        "calmar": (cum / max_dd) if max_dd > 0 else None,
        "sharpe": (mean / sd * math.sqrt(len(per))) if sd > 0 else None,
        "min_edge_c": min(r["net_ev"] * 100.0 for r in admitted),
        "max_edge_c": max(r["net_ev"] * 100.0 for r in admitted),
    }


# == multi-knob admission ======================================================
# Knob names mirror the directive; every value is in the unit the REPO uses:
#   gates_min_cushion_z       cushion_z (dimensionless z, SHADOW-MODE gate)
#   min_depth_contracts       contracts of depth at our price (gate check)
#   momentum_field / momentum_pct  recorded velocity field + percentile floor
#   model_min_edge_cents      CENTS per contract, net of fees (signals.py)
#   min_ev_edge_pct           DOLLARS per contract (risk.py:302); 0.025 = 2.5c
#   taker_min_net_edge_cents  CENTS, taker path only: no effect on this tape
DEFAULT_KNOBS = {
    "gates_min_cushion_z": 0.0,       # 0.0 = gate off (shadow-mode equivalent)
    "min_depth_contracts": 10.0,     # repo default; NOT recorded on the tape
    "momentum_field": None,          # None = momentum gate off
    "momentum_pct": None,
    # Stage-1 directive values (B section 5 step 2 / C step 3).
    "model_min_edge_cents": 1.25,
    "min_ev_edge_pct": 0.0125,        # same 1.25c in risk.py's dollar unit
    "taker_min_net_edge_cents": 1.00,
}

DEPTH_KEYS = ("depth_contracts", "depth", "depth_at_price")


def percentile(values, pct):
    """Linear-interpolated percentile of a distribution (no numpy here)."""
    if not values:
        return None
    s = sorted(values)
    i = (len(s) - 1) * pct
    lo = int(i)
    if lo + 1 >= len(s):
        return s[-1]
    return s[lo] + (s[lo + 1] - s[lo]) * (i - lo)


def momentum_threshold(rows, field, pct):
    """Percentile of the recorded |field| distribution, in the field's own unit."""
    return percentile([abs(r[field]) for r in rows if r.get(field) is not None],
                      pct)


def edge_floor_c(knobs):
    """The binding NET edge floor in cents: the two edge knobs are the same
    quantity in different units, so the effective floor is their maximum."""
    return max(float(knobs["model_min_edge_cents"]),
               float(knobs["min_ev_edge_pct"]) * 100.0)


def admit_row(row, knobs):
    """Does one tape row clear every priced knob? Returns (ok, reason)."""
    edge = row["net_ev"] * 100.0
    if edge < edge_floor_c(knobs) - 1e-9:
        return False, "net_ev %+.4fc < floor %.4fc" % (edge, edge_floor_c(knobs))
    cz = knobs["gates_min_cushion_z"]
    if cz > 0.0 and (row.get("cushion_z") or 0.0) < cz - 1e-12:
        return False, "cushion_z %.3f < %.3f" % (row.get("cushion_z") or 0.0, cz)
    dmin = knobs["min_depth_contracts"]
    if dmin > 0.0:
        for key in DEPTH_KEYS:
            if key in row:
                if (row.get(key) or 0.0) < dmin - 1e-9:
                    return False, "depth %s < %.1f" % (row.get(key), dmin)
                break
        # No depth column on the tape: the depth gate is UNMEASURABLE here, not
        # passed. The caller must report that, never treat it as satisfied.
    mp, field = knobs["momentum_pct"], knobs["momentum_field"]
    if field is not None and mp is not None and row.get(field) is not None:
        thr = knobs.get("_mom_thr")
        if thr is None:
            thr = 0.0
        if abs(row[field]) < thr - 1e-15:
            return False, "|%s| %.3e < %.3e" % (field, abs(row[field]), thr)
    return True, "admitted"


def knobs_stats(rows, knobs, contracts=1.0, bankroll=DEFAULT_BANKROLL):
    """Score one knob set under the directive's objective and constraints."""
    mom_thr = None
    if knobs.get("momentum_field") is not None and knobs.get("momentum_pct") is not None:
        mom_thr = momentum_threshold(rows, knobs["momentum_field"],
                                     knobs["momentum_pct"])
    k = dict(knobs)
    k["_mom_thr"] = mom_thr
    admitted = [r for r in rows if admit_row(r, k)[0]]
    out = {
        "knobs": {a: b for a, b in k.items() if not a.startswith("_")},
        "momentum_threshold": mom_thr,
        "depth_measurable": any(key in r for r in rows for key in DEPTH_KEYS),
        "admitted": len(admitted),
    }
    if not admitted:
        out.update({"net_pnl": 0.0, "all_lose_pnl": 0.0, "max_dd": 0.0,
                    "calmar": None, "calmar_bound": None, "score": None,
                    "min_edge_c": None, "max_edge_c": None})
        out["constraints"] = {"n_admitted_ge_20": False, "pnl_positive": False,
                              "dd_le_4pct": False, "no_negative_ev_row": True}
        return out
    per = [r["net_ev"] * contracts for r in admitted]
    cum = peak = max_dd = 0.0
    for p in per:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    all_lose = -sum((r["entry_price_cents"] / 100.0 + (r.get("fee") or 0.0))
                    * contracts for r in admitted)
    calmar = (cum / max_dd) if max_dd > 0 else None
    calmar_bound = (cum / abs(all_lose)) if all_lose < 0 else None
    score = calmar_bound * math.log(1.0 + len(admitted)) if calmar_bound else None
    n = len(admitted)
    out.update({
        "net_pnl": cum,
        "all_lose_pnl": all_lose,
        "max_dd": max_dd,
        "calmar": calmar,
        "calmar_bound": calmar_bound,
        "score": score,
        "min_edge_c": min(r["net_ev"] * 100.0 for r in admitted),
        "max_edge_c": max(r["net_ev"] * 100.0 for r in admitted),
    })
    out["constraints"] = {
        "n_admitted_ge_20": n >= 20,
        "pnl_positive": cum > 0.0,
        "dd_le_4pct": abs(all_lose) <= DEFAULT_DD_PCT * bankroll,
        "no_negative_ev_row": all(r["net_ev"] >= -1e-12 for r in admitted),
    }
    out["dd_budget_dollars"] = DEFAULT_DD_PCT * bankroll
    return out


def pass_all(stats_row):
    """Every hard constraint AND every check the tape can actually measure."""
    c = stats_row["constraints"]
    return (c["n_admitted_ge_20"] and c["pnl_positive"] and c["dd_le_4pct"]
            and c["no_negative_ev_row"])


def _rank_key(item):
    """Feasible first (by score), then infeasible by score, then by N."""
    s = item["score"] if item["score"] is not None else -1.0
    return (0 if pass_all(item) else 1, -s, -item["admitted"])


def grid(rows, base, **axes):
    """Cartesian product over `axes`, each a list of values, over `base`."""
    keys = list(axes)
    out = []

    def rec(i, acc):
        if i == len(keys):
            out.append(dict(acc))
            return
        for v in axes[keys[i]]:
            acc[keys[i]] = v
            rec(i + 1, acc)
    rec(0, dict(base))
    return out


def sweep(rows, base, contracts=1.0, bankroll=DEFAULT_BANKROLL):
    """Score every knob set; keep the tape's own momentum thresholds cached."""
    cands = []
    for knobs in base:
        cands.append(knobs_stats(rows, knobs, contracts, bankroll))
    cands.sort(key=_rank_key)
    return cands


def summarize(cands, limit=None):
    """Ranked candidate rows, one per knob set, terse enough to read."""
    rows = []
    for c in cands[:limit] if limit else cands:
        rows.append({
            "score": None if c["score"] is None else round(c["score"], 4),
            "admitted": c["admitted"],
            "net_pnl": round(c["net_pnl"], 4),
            "all_lose_pnl": round(c["all_lose_pnl"], 4),
            "max_dd_ev_curve": round(c["max_dd"], 6),
            "calmar": None if c["calmar"] is None else round(c["calmar"], 4),
            "calmar_bound": (None if c["calmar_bound"] is None
                             else round(c["calmar_bound"], 4)),
            "min_edge_c": None if c["min_edge_c"] is None else round(c["min_edge_c"], 4),
            "constraints": c["constraints"],
            "knobs": c["knobs"],
        })
    return rows


STAGE1_CUSHION = [0.0, 0.40, 0.55, 0.70, 0.85, 1.00, 1.35]
# 0.0 is NOT a directive value: it is the shadow-mode anchor (gate off), swept
# so the cost of arming the cushion gate is measurable against zero.
STAGE1_DEPTH = [10, 15, 20, 25, 40, 50]
STAGE1_MOMENTUM = [0.0, 0.10, 0.25, 0.50, 0.75, 0.90]
STAGE2_EDGE = [1.00, 1.25, 1.50, 1.75, 2.00, 2.50]
STAGE2_EV_PCT = [0.010, 0.015, 0.020, 0.025, 0.035]
STAGE2_TAKER = [0.85, 1.00, 1.25, 1.50]


# == sizing-fraction drawdown grid (ALPHA 2026-12-05) ==========================
# Per-trade fraction of bankroll, not a contract count: the goal's constraint
# (3) (max DD <= 4% of bankroll) is a SIZING constraint, so it is measured
# across a fraction grid on the stage-1-lock admission set. Per row the dollar
# cap is fraction * bankroll, converted to contracts with the LIVE path's own
# rule (signals.floor_contracts 0.01 lot, then sizing.py's cash clamp), so the
# grid prices what the code can actually express, including the rows the lot
# floor would drop.
# 0.0005-0.002 bracket the 0.01-lot floor's drop-out point at the ~$10-13
# bankrolls: below it the per-trade cap rounds to zero contracts and the row
# silently disappears from N_admitted.
SIZING_FRACTIONS = [0.0005, 0.001, 0.002, 0.0025, 0.005, 0.01, 0.02, 0.05, 0.50]
# The bankrolls the account actually holds, plus a healthy one for contrast.
SIZING_BANKROLLS = [10.34, 12.55, 12.96, 250.0]


def _settle_epoch(row):
    """Approximate settle epoch: ts + minutes_left (15m series default)."""
    import datetime
    ts = row.get("ts")
    if not ts:
        return None
    try:
        t = datetime.datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None
    ml = row.get("minutes_left")
    return t + ((float(ml) if isinstance(ml, (int, float)) else 15.0) * 60.0)


def _sized_row(row, fraction, bankroll):
    """One tape row sized at `fraction` of bankroll, mirroring sizing.py.

    Returns (contracts, cash_out_dollars) or None when the 0.01 lot floor or
    the cash clamp drops the trade. Maker path only: the tape's fee column is
    the series maker fee (0.0 on the 15M series), so cash_out carries no fee.
    """
    price = (row["entry_price_cents"] + (row.get("fee") or 0.0)) / 100.0
    if price <= 0:
        return None
    cap = max(0.0, fraction * bankroll)
    if cap <= 0:
        return None
    contracts = max(0.0, floor_to_lot(cap / price))
    while contracts > 0 and fees.buy_cash_out(
            contracts, price, taker=False, series=None) > cap + 1e-9:
        contracts = round(contracts - 0.01, 2)
    if contracts < 0.01:
        return None
    return contracts, fees.buy_cash_out(contracts, price, taker=False,
                                         series=None)


def floor_to_lot(n):
    """The live path's 0.01-contract floor (signals.floor_contracts)."""
    import math
    return math.floor(float(n) * 100) / 100


def cluster_premium(events):
    """Max simultaneously-open all-lose premium (dollars), by event sweep.

    `events` is a list of (open_ts, settle_ts, premium_dollars). Positions on
    the 15m series settle at their own close, so overlapping rows are the true
    concurrent-risk cluster; the whole-tape sum is the worst case of treating
    every recorded row as one bet.
    """
    marks = []
    for o, s, prem in events:
        if s is None:
            continue
        marks.append((o, 1, prem))
        marks.append((s, 0, -prem))
    marks.sort(key=lambda m: (m[0], m[1]))
    open_prem = 0.0
    peak = 0.0
    for _, _, delta in marks:
        open_prem += delta
        peak = max(peak, open_prem)
    return peak


def sizing_grid_stats(rows, knobs, fraction, bankroll):
    """Drawdown-surface numbers for one (fraction, bankroll) point."""
    admitted = [r for r in rows if admit_row(r, knobs)[0]]
    out = {"fraction": fraction, "bankroll": bankroll,
           "admitted": len(admitted)}
    if not admitted:
        out.update({"traded": 0, "net_pnl": 0.0, "premium_dollars": 0.0,
                    "premium_pct": 0.0, "max_dd_ev_curve": 0.0,
                    "cluster_premium_pct": 0.0, "taker_fee_drag_pct": 0.0,
                    "dd_ok": True, "n_ok": False, "pnl_ok": False})
        return out
    traded = []
    for r in admitted:
        sized = _sized_row(r, fraction, bankroll)
        if sized:
            traded.append((r, sized[0], sized[1]))
    if not traded:
        out.update({"traded": 0, "net_pnl": 0.0, "net_pnl_pct": 0.0,
                    "premium_dollars": 0.0, "premium_pct": 0.0,
                    "max_dd_ev_curve": 0.0, "cluster_premium_pct": 0.0,
                    "taker_fee_drag_pct": 0.0, "min_contracts": 0.0,
                    "dd_ok": True, "n_ok": False, "pnl_ok": False,
                    "dropped_by_lot_floor": len(admitted)})
        return out
    per = [r["net_ev"] * c for r, c, _ in traded]
    cum = peak = max_dd = 0.0
    for p in per:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    premium = sum(cash for _, _, cash in traded)
    events = []
    fee_drag = 0.0
    for r, c, cash in traded:
        ts = row_open_epoch(r)
        events.append((ts, _settle_epoch(r), cash))
        price = r["entry_price_cents"] / 100.0
        fee_drag += (fees.taker_fee_cents(c, price) / 100.0)
    cluster = cluster_premium(events)
    n = len(traded)
    out.update({
        "traded": n,
        "net_pnl": round(cum, 6),
        "net_pnl_pct": round(cum / bankroll * 100.0, 4),
        "premium_dollars": round(premium, 6),
        "premium_pct": round(premium / bankroll * 100.0, 4),
        "max_dd_ev_curve": round(max_dd, 6),
        "cluster_premium_pct": round(cluster / bankroll * 100.0, 4),
        "taker_fee_drag_pct": round(fee_drag / bankroll * 100.0, 4),
        "min_contracts": min(c for _, c, _ in traded),
        "dd_ok": premium <= DEFAULT_DD_PCT * bankroll + 1e-9,
        "n_ok": n >= 20,
        "pnl_ok": cum > 0.0,
    })
    return out


def row_open_epoch(row):
    import datetime
    ts = row.get("ts")
    try:
        return datetime.datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return 0.0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tape", default=DEFAULT_TAPE)
    ap.add_argument("--contracts", type=float, default=1.0)
    ap.add_argument("--thresholds", default=",".join(str(t) for t in DEFAULT_THRESHOLDS))
    ap.add_argument("--stage", type=int, choices=(1, 2), default=None,
                    help="two-stage multi-knob scoring under the directive objective")
    ap.add_argument("--bankroll", type=float, default=DEFAULT_BANKROLL)
    ap.add_argument("--sizing-grid", action="store_true",
                    help="per-trade fraction x bankroll drawdown surface")
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args(argv)

    if not os.path.exists(args.tape):
        print(json.dumps({"ok": False, "error": "tape not found: %s" % args.tape}))
        return 2
    rows = load_rows(args.tape)
    if not rows:
        print(json.dumps({"ok": False, "error": "no usable rows in %s" % args.tape}))
        return 2

    thresholds = [float(t) for t in args.thresholds.split(",") if t.strip()]

    if args.sizing_grid:
        knobs = dict(DEFAULT_KNOBS)
        sizing_grid = [sizing_grid_stats(rows, knobs, f, b)
                for b in SIZING_BANKROLLS for f in SIZING_FRACTIONS]
        # The largest fraction whose whole-tape premium stays inside the DD
        # budget. premium_pct is linear in the fraction once the 0.01-lot
        # cent-quantisation at the small end is behind it, so solve from the
        # 5% point (cap $0.63-12.50/trade), never from a quantised sub-$0.10
        # cap that understates the premium.
        anchor = [g for g in sizing_grid
                  if g["bankroll"] == 12.55 and g["fraction"] == 0.05
                  and g["traded"]]
        f_max = (0.05 * DEFAULT_DD_PCT * 100.0 / anchor[0]["premium_pct"]
                 if anchor and anchor[0]["premium_pct"] > 0 else None)
        print(json.dumps({
            "ok": True, "mode": "sizing_grid", "tape": args.tape,
            "rows": len(rows), "knobs": dict(DEFAULT_KNOBS),
            "dd_budget_pct": DEFAULT_DD_PCT * 100.0,
            "fractions_pct": [f * 100.0 for f in SIZING_FRACTIONS],
            "bankrolls": SIZING_BANKROLLS,
            "f_max_whole_tape_pct": (round(f_max, 4) if f_max else None),
            "grid": sizing_grid,
            "satisfies_dd_and_n": [
                {"fraction_pct": g["fraction"] * 100.0,
                 "bankroll": g["bankroll"], "traded": g["traded"],
                 "premium_pct": g["premium_pct"], "cluster_pct": g["cluster_premium_pct"]}
                for g in sizing_grid if g["dd_ok"] and g["n_ok"]],
        }, indent=2))
        return 0

    if args.stage == 1:
        # Flow & risk gates. Momentum gate OFF is one of the swept values, so
        # the grid separates "gate armed at percentile p" from "no gate".
        base = DEFAULT_KNOBS
        cands = grid(rows, base,
                     gates_min_cushion_z=STAGE1_CUSHION,
                     min_depth_contracts=[float(d) for d in STAGE1_DEPTH],
                     momentum_pct=STAGE1_MOMENTUM + [None])
        # momentum_field None = gate off; a percentile value arms the gate.
        for c in cands:
            if c["momentum_pct"] is None:
                c["momentum_field"] = None
            else:
                c["momentum_field"] = "momentum_velocity_1m"
        scored = sweep(rows, cands, args.contracts, args.bankroll)
        # The momentum percentile needs the field name set BEFORE scoring; the
        # loop above already did that, so re-derive any candidate that scored
        # with the field missing.
        print(json.dumps({
            "ok": True, "stage": 1, "tape": args.tape, "rows": len(rows),
            "bankroll": args.bankroll, "dd_budget": DEFAULT_DD_PCT * args.bankroll,
            "objective": "Calmar_bound * ln(1+N); N>=20, net PnL>0, DD<=4% bankroll",
            "momentum_distribution_bps_per_s": dict(
                field="momentum_velocity_1m (per-minute spot velocity)",
                **{"pct_%s" % p: round(
                    momentum_threshold(rows, "momentum_velocity_1m", p) * 166.6667, 4)
                   for p in STAGE1_MOMENTUM}),
            "candidates": len(scored),
            "top": summarize(scored, args.limit),
            "best_n_ge_20": summarize(
                [c for c in scored if c["admitted"] >= 20], 5),
        }, indent=2))
        return 0

    if args.stage == 2:
        base = dict(DEFAULT_KNOBS)
        cands = grid(rows, base,
                     model_min_edge_cents=STAGE2_EDGE,
                     min_ev_edge_pct=STAGE2_EV_PCT,
                     taker_min_net_edge_cents=STAGE2_TAKER)
        scored = sweep(rows, cands, args.contracts, args.bankroll)
        print(json.dumps({
            "ok": True, "stage": 2, "tape": args.tape, "rows": len(rows),
            "bankroll": args.bankroll, "dd_budget": DEFAULT_DD_PCT * args.bankroll,
            "objective": "Calmar_bound * ln(1+N); N>=20, net PnL>0, DD<=4% bankroll",
            "stage1_lock": dict(DEFAULT_KNOBS),
            "candidates": len(scored),
            "top": summarize(scored, args.limit),
            "best_n_ge_20": summarize(
                [c for c in scored if c["admitted"] >= 20], 5),
            "n_feasible": sum(1 for c in scored if pass_all(c)),
        }, indent=2))
        return 0

    out = [stats(rows, t, args.contracts) for t in thresholds]
    # Rank by the metrics the sweep can actually separate: per-candidate
    # Sharpe (event-driven, not annualised), then admitted count. Calmar is
    # reported but NOT ranked on: an all-positive-EV admitted set has zero
    # drawdown by construction, so it cannot discriminate between floors.
    eligible = [s for s in out if s["admitted"] and s["net_pnl"] > 0]
    ranked = sorted(eligible, key=lambda s: (-(s["sharpe"] or 0.0), -s["admitted"]))
    # Floors whose admitted set is indistinguishable from the best one: the
    # same count AND the same net PnL to 6 decimals. A floor choice inside an
    # equivalence class is a risk-budget judgement, not a measurable edge.
    best = ranked[0] if ranked else None
    equivalent = []
    if best:
        for s in eligible:
            if (s["admitted"] == best["admitted"]
                    and abs(s["net_pnl"] - best["net_pnl"]) < 1e-6):
                equivalent.append(s["threshold_c"])
    print(json.dumps({
        "ok": True,
        "tape": args.tape,
        "rows": len(rows),
        "contracts": args.contracts,
        "edge_cents_basis": "net_ev * 100 (net of fees)",
        "sweep": out,
        "net_positive_floors": [s["threshold_c"] for s in eligible],
        "best_by_sharpe": best["threshold_c"] if best else None,
        "equivalent_floors": equivalent,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())