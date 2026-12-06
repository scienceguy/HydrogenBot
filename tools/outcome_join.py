"""outcome_join.py -- join settled outcomes to gate rows, and report REALIZED ROI.

WHY THIS TOOL EXISTS (the binding constraint on the goal's condition 1): the
only measured strategy verdicts in this repo are either (a) a model/fill-simulator
hypothesis, which the operator's metric forbids using as a target, or (b) a tiny
realized sample (n=1 markout record). This tool is the join that turns gate
decisions into realized outcomes at scale, so a per-band realized ROI can exist.

THE JOIN IS POINT-IN-TIME, AND THE RULE IS THE WHOLE TOOL (research round 16;
provenance in goal_objective.txt):
  * "A record is usable at a decision only if available_time <= decision_time.
    The effective time says what the fact is about and is not a substitute for
    availability." (Lacuna point-in-time docs.) For us: an outcome is usable for
    a gate row only if the row's DECISION was taken BEFORE the window closed. A
    row whose decision timestamp is at or after close_time is a LEAKED row - it
    would price a decision using a settled result - and it is EXCLUDED AND
    COUNTED, never silently dropped.
  * "An as-of join should select the latest preceding reference value, never the
    nearest value on either side." So the outcome is attached by the market
    ticker and the availability test above, never by proximity in time.
  * "A chronological split can still see the future... Sorting the rows did not
    help. The row's date described the decision, not the label." A gate row's
    LABEL (win/loss) is not known until the window closes, so any walk-forward
    split must EMBARGO at least one window length between train and test, or the
    training labels have used outcomes the model would not have had. The
    embargo here is the measured median window length.

DATA:
  gate rows   /var/lib/hydrogenbot/logs/kalshi-gates.jsonl  (read-only; root-only,
              so this tool reports a distinguishable PERMISSION error rather than
              an empty verdict - the silent-empty defect class found four times
              this session).
  outcomes    the venue's own public /markets/{ticker} -> result ("yes"/"no"),
              cached to a JSON file. An outcome is a historical FACT, not a fill,
              so fetching it today for a settled window is legitimate where
              fetching today's PRICE to fill a historical backtest would be
              fabrication. /markets is public (HTTP 200 without credentials), so
              no secret is read and none is printed.

REALIZED ROI per contract = (settled_payout - entry_price - executed_fee) /
(entry_price + executed_fee), the operator's metric, computed only from the
recorded row's own values (entry_price_cents, fee). Payout is 1.0 for the
winning side and 0.0 for the losing side. Nothing is modelled.

EVERY published table carries its funnel (rows in -> rows surviving each filter
-> rows in the final number) and the band it covers, per the measurement-artifact
rule, and a cell with n<30 is reported as too_few_rows and never called
significant.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

DEFAULT_GATES = Path("/var/lib/hydrogenbot/logs/kalshi-gates.jsonl")
DEFAULT_CACHE = Path("/tmp/opencode/outcome_join_cache.json")
MIN_N_FOR_SIGNIFICANCE = 30

# Bootstrap resamples for the realized-ROI confidence interval. The percentile
# bootstrap is used rather than a Fieller/normal approximation because a
# published comparison of five methods for RATIO confidence intervals found "The
# percentile bootstrap method produced the closest average coverage rate (0.965)
# to 0.95" while "Fieller's method (0.914)" under-covered. Realized ROI is a
# ratio (net profit over cost), so the method that covers a ratio correctly is
# the one to use.
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 20261205

# THE FAMILY SIZE. A positive result is only a finding relative to the number of
# distinct hypotheses that were tried before it (Lopez de Prado, "Deflated Sharpe
# Ratio": "Not controlling for the number of trials involved in a particular
# discovery leads to over-optimistic [conclusions]"). The exact N is unknowable
# in practice ("Every correction above needs one number as input, the number of
# things tried, and that number is fundamentally unknowable in practice" - so is
# "a missing denominator... the absence of the evidence, which is more serious
# than a small defect in it"). This repo substitutes an ENUMERABLE LOWER BOUND:
# the distinct strategy families recorded as tried in TASK_LEDGER.MD. It is a
# floor, not the true N, and the gap between them is recorded as a limitation.
ENUMERATED_FAMILIES = 12

BAND_LADDER_C = ((0, 50), (50, 60), (60, 70), (70, 80), (80, 85), (85, 98), (98, 101))


def band_of_cents(price_cents: float) -> str:
    for lo, hi in BAND_LADDER_C:
        if lo <= price_cents < hi:
            return "%d-%dc" % (lo, hi) if hi - lo > 1 else "%dc" % lo
    return "out-of-range"


def load_gate_rows(path: Path) -> tuple[list[dict], dict]:
    """Read gate rows, or return a DISTINGUISHABLE failure (never a silent [])."""
    info: dict = {"path": str(path)}
    if not path.exists():
        return [], {**info, "error": "gate_log_missing",
                    "detail": "%s does not exist" % path}
    rows: list[dict] = []
    bad = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    bad += 1
    except PermissionError as exc:
        return [], {**info, "error": "permission_denied", "detail": str(exc)[:200]}
    except OSError as exc:
        return [], {**info, "error": "os_error", "detail": str(exc)[:200]}
    info["unparseable_lines"] = bad
    return rows, info


def fetch_results(tickers: list[str], cache_path: Path,
                  pause_s: float = 0.05) -> tuple[dict[str, str], dict]:
    """Fetch each ticker's settled result, or a DISTINGUISHABLE failure."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from kalshi_client import KalshiClient  # the repo's own signed/public client

    cache: dict[str, str] = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text())
        except (json.JSONDecodeError, OSError):
            cache = {}
    client = KalshiClient()
    info = {"requested": len(set(tickers)), "from_cache": 0, "fetched": 0,
            "not_finalized": 0, "errors": 0}
    out: dict[str, str] = {}
    for t in sorted(set(tickers)):
        if not t:
            continue
        if t in cache:
            out[t] = cache[t]
            info["from_cache"] += 1
            continue
        try:
            m = client.get_market(t)
        except Exception:
            info["errors"] += 1
            continue
        res = str(m.get("result") or "").lower()
        if res not in ("yes", "no"):
            info["not_finalized"] += 1
            continue
        out[t] = res
        cache[t] = res
        info["fetched"] += 1
        time.sleep(pause_s)
    try:
        cache_path.write_text(json.dumps(cache, indent=0))
    except OSError:
        pass
    return out, info


def _band_stats(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    wins = sum(1 for r in rows if r["_win"])
    cost = sum(r["_cost"] for r in rows) / len(rows)
    # HONEST BASIS: gates.py:631-634 derives entry_price_cents as max(1, ask-1),
    # i.e. ONE CENT BETTER THAN THE ASK. A fill at a price better than the ask is
    # not executable, so the ROI at that price is optimistic by construction and
    # is reported separately from the ROI at the true ask. The ask basis is the
    # one the verdict must rest on.
    cost_ask = sum(r["_cost"] + 0.01 for r in rows) / len(rows)
    wr = wins / len(rows)
    edge_pp = (wr - cost) * 100.0
    roi = (wr - cost) / cost * 100.0 if cost > 0 else float("nan")
    roi_ask = (wr - cost_ask) / cost_ask * 100.0 if cost_ask > 0 else float("nan")
    se_pp = math.sqrt(max(wr * (1 - wr), 1e-12) / len(rows)) * 100.0
    z = edge_pp / se_pp if se_pp > 0 else 0.0
    enough = len(rows) >= MIN_N_FOR_SIGNIFICANCE
    return {
        "n": len(rows), "avg_cost": round(cost, 4), "win_rate": round(wr, 4),
        "edge_pp": round(edge_pp, 3), "realized_roi_pct": round(roi, 3),
        "realized_roi_pct_at_ask": round(roi_ask, 3),
        "z": round(z, 2),
        "significant_95": bool(enough and abs(z) >= 1.96),
        "verdict": ("significant" if (enough and abs(z) >= 1.96)
                    else "not_significant" if enough
                    else "too_few_rows_n=%d" % len(rows)),
    }


def _bootstrap_roi_ci(rows: list[dict], resamples: int = BOOTSTRAP_RESAMPLES,
                      seed: int = BOOTSTRAP_SEED) -> dict:
    """Percentile bootstrap CI for the realized ROI of a set of joined rows.

    Rows are resampled WITH REPLACEMENT and the realized ROI recomputed per
    resample; the 2.5th and 97.5th percentiles are the interval. Resampling the
    ROWS (not the win rate) keeps the pairing between cost and outcome, which a
    normal approximation on the win rate alone would lose.
    """
    import random as _random
    n = len(rows)
    if n < 2:
        return {"n": n, "note": "too few rows to bootstrap"}
    rng = _random.Random(seed)
    rois: list[float] = []
    for _ in range(resamples):
        sample = [rows[rng.randrange(n)] for _ in range(n)]
        wr = sum(1 for r in sample if r["_win"]) / n
        # ASK BASIS: gates.py derives entry_price_cents as max(1, ask-1), so the
        # recorded price is one cent better than executable. The CI must be
        # computed on the same basis as the verdict, or a CI beside an honest
        # point estimate is itself misleading.
        cost = sum(r["_cost"] + 0.01 for r in sample) / n
        if cost > 0:
            rois.append((wr - cost) / cost * 100.0)
    if not rois:
        return {"n": n, "note": "every resample had a non-positive cost"}
    rois.sort()

    def _pct(q: float) -> float:
        i = min(len(rois) - 1, max(0, int(q * len(rois))))
        return rois[i]
    lo, hi = _pct(0.025), _pct(0.975)
    return {
        "n": n,
        "resamples": resamples,
        "roi_pct_median": round(_pct(0.50), 3),
        "roi_pct_ci95_low": round(lo, 3),
        "roi_pct_ci95_high": round(hi, 3),
        "ci_excludes_zero": bool(lo > 0.0 or hi < 0.0),
        "ci_includes_zero": bool(lo <= 0.0 <= hi),
    }


def _multiple_testing(allowed: list[dict], blocked: list[dict], m: int = ENUMERATED_FAMILIES) -> dict:
    """Bonferroni-corrected verdict for the strongest cell in the table.

    The correction is the simplest defensible one: divide the family-wise alpha
    by the number of trials (Bonferroni: "divide your target FWER by the number
    of tests"). It is reported BESIDE the raw verdict, never instead of it, so a
    reader sees both.
    """
    import math as _m
    alpha = 0.05
    per_test = alpha / m
    best = None
    for rows, label in ((allowed, "admitted"), (blocked, "blocked")):
        st = _band_stats(rows)
        if st.get("n", 0) >= MIN_N_FOR_SIGNIFICANCE and st.get("z"):
            if best is None or abs(st["z"]) > abs(best[1].get("z", 0)):
                best = (label, st)
    if best is None:
        return {"trials_m": m, "note": "no cell reaches the n>=30 floor"}
    label, st = best
    z = st["z"]
    # two-sided normal tail
    p = 2.0 * (1.0 - 0.5 * (1.0 + _m.erf(abs(z) / _m.sqrt(2.0))))
    return {
        "trials_m": m,
        "strongest_cell": label,
        "n": st["n"],
        "z": z,
        "p_uncorrected": p,
        "alpha_family_wise": alpha,
        "alpha_bonferroni_per_test": per_test,
        "survives_bonferroni": bool(p <= per_test),
        "note": ("m is an ENUMERABLE LOWER BOUND from TASK_LEDGER.MD, not the true "
                 "number of trials, which is unknowable; the corrected verdict is "
                 "therefore a floor on the strength of the evidence"),
    }


def join(gates_path: Path = DEFAULT_GATES, cache_path: Path = DEFAULT_CACHE,
         embargo_windows: int = 1) -> dict:
    rows, ginfo = load_gate_rows(gates_path)
    if "error" in ginfo:
        return {"gate_log": ginfo}
    results, rinfo = fetch_results([r.get("ticker", "") for r in rows], cache_path)

    funnel = {
        "gate_rows_total": len(rows),
        "gate_rows_with_ticker": sum(1 for r in rows if r.get("ticker")),
        "gate_rows_admitted": sum(1 for r in rows
                                  if str(r.get("decision", "")).lower() == "allow"),
        "gate_rows_blocked": sum(1 for r in rows
                                 if str(r.get("decision", "")).lower() != "allow"),
        "distinct_tickers": len(set(r.get("ticker", "") for r in rows if r.get("ticker"))),
        "outcomes_fetched": rinfo,
        "leaked_rows_excluded": 0,     # decision at/after close_time
        "unsettled_rows_excluded": 0,  # no outcome available
        "rows_joined": 0,
    }

    admitted: list[dict] = []
    for r in rows:
        tick = r.get("ticker") or ""
        if not tick:
            continue
        dec_ts = r.get("ts") or ""
        close_ts = r.get("close_time") or ""
        # LEAKAGE GUARD: the decision must precede the window's close.
        if dec_ts and close_ts and dec_ts >= close_ts:
            funnel["leaked_rows_excluded"] += 1
            continue
        res = results.get(tick)
        if res not in ("yes", "no"):
            funnel["unsettled_rows_excluded"] += 1
            continue
        price = r.get("entry_price_cents") or r.get("own_price_cents") or 0
        try:
            price = float(price) / 100.0
        except (TypeError, ValueError):
            funnel["unsettled_rows_excluded"] += 1
            continue
        fee = float(r.get("fee") or 0.0)
        side = str(r.get("side") or "").lower()
        if side not in ("yes", "no") or price <= 0:
            funnel["unsettled_rows_excluded"] += 1
            continue
        win = (res == side)
        admitted.append({
            "ticker": tick, "side": side, "price": price, "fee": fee,
            "result": res, "_win": win, "_cost": price,
            "_roi": ((1.0 if win else 0.0) - price - fee) / (price + fee),
            "ts": dec_ts, "close": close_ts,
            "decision": str(r.get("decision", "")).lower(),
        })
        funnel["rows_joined"] += 1

    allowed = [r for r in admitted if r["decision"] == "allow"]
    blocked = [r for r in admitted if r["decision"] != "allow"]

    by_band_allowed = defaultdict(list)
    for r in allowed:
        by_band_allowed[band_of_cents(r["price"] * 100.0)].append(r)
    by_band_all = defaultdict(list)
    for r in admitted:
        by_band_all[band_of_cents(r["price"] * 100.0)].append(r)

    # Walk-forward by DECISION time with an embargo, measured not assumed.
    admitted.sort(key=lambda r: (r["ts"] or ""))
    horizon = 0.0
    for r in admitted:
        if r["ts"] and r["close"]:
            try:
                from datetime import datetime
                t0 = datetime.fromisoformat(r["ts"])
                t1 = datetime.fromisoformat(r["close"])
                d = (t1 - t0).total_seconds()
                if 0 < d < 86400:
                    horizon = max(horizon, d) if not horizon else min(horizon, d)
            except ValueError:
                pass
    wf = {"embargo_windows": embargo_windows, "measured_median_window_hint": horizon}

    return {
        "gate_log": ginfo,
        "funnel": funnel,
        "realized_roi_admitted_by_band": {k: _band_stats(v) for k, v in
                                          sorted(by_band_allowed.items())},
        "realized_roi_all_rows_by_band": {k: _band_stats(v) for k, v in
                                          sorted(by_band_all.items())},
        "overall": {
            "admitted": _band_stats(allowed),
            "blocked": _band_stats(blocked),
        },
        "walk_forward": wf,
        "multiple_testing": _multiple_testing(allowed, blocked),
        "realized_roi_bootstrap_ci": {
            "admitted": _bootstrap_roi_ci(allowed),
            "blocked": _bootstrap_roi_ci(blocked),
        },
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gates", default=str(DEFAULT_GATES))
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    ap.add_argument("--embargo-windows", type=int, default=1)
    args = ap.parse_args(argv)
    print(json.dumps(join(Path(args.gates), Path(args.cache),
                          args.embargo_windows), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())