#!/usr/bin/env python3
"""Counterfactual replay: what would the recorded gate decisions have earned?

The floor/knob decisions (GATES_MIN_CUSHION_Z, the edge floor, the entry
window) all end at the same question: the candidates the gate BLOCKED -
what would they have settled to at their recorded entry prices? This tool
answers it from the recorded evidence alone:

  1. read a gate-decision log (kalshi-gates.jsonl or the counterfactual
     recorder's counterfactual_log.jsonl - the same fields);
  2. join each candidate's ticker to the venue's PUBLIC settlement record
     (GET /markets?tickers=..., up to 100 per call - an unknown or
     unsettled ticker returns no usable result and is reported as such,
     never estimated);
  3. apply the executed cent-grid economics: YES settles 100c, NO settles
     0c, the maker fee from the recorded row (zero on the 15M quadratic
     series), entry at the recorded resting price;
  4. aggregate per z-bucket and per floor threshold - the exact numbers a
     knob decision needs (the revert-trigger input).

Usage:
    python3 tools/counterfactual_replay.py --log /var/lib/hydrogenbot/logs/kalshi-gates.jsonl
    python3 tools/counterfactual_replay.py --log <path> --floor 0.50 --json out.json

The fill caveat is structural: this computes the settlement outcome of a
candidate whose entry price was recorded, NOT a fill - the winner's curse
(adverse selection on the fills that occur) is unmeasured here and is the
reason the numbers are an UPPER BOUND, reported as such in the output.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from collections import defaultdict

VENUE = "https://api.elections.kalshi.com/trade-api/v2"
DEFAULT_LOG = "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"

Z_BUCKETS = [
    ("<0.05", lambda z: z < 0.05),
    ("0.05-0.50", lambda z: 0.05 <= z < 0.50),
    ("0.50-0.96", lambda z: 0.50 <= z < 0.96),
    (">=0.96", lambda z: z >= 0.96),
]


def read_rows(path: str) -> list:
    rows = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def fetch_settlements(tickers: list, timeout: int = 20) -> dict:
    """{ticker: result} from the venue's public settlement records.

    A tickers-only filter returns ONE unpaged response; a ticker with no
    market (a typo, or a window still open) is simply absent - never a 404,
    so an unknown ticker reads as "no result" and is reported as UNSETTLED.
    """
    out = {}
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        # the /markets tickers filter is ONE comma-joined parameter (the
        # repeated-parameter form is the margin endpoint's and returns 400
        # here - measured 2026-12-17)
        query = "tickers=" + urllib.parse.quote(",".join(chunk), safe="")
        url = f"{VENUE}/markets?{query}"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # reviewed: a network/venue failure leaves the tickers unresolved, never estimated
            print(f"WARN: settlement lookup failed ({len(chunk)} tickers): {e}", file=sys.stderr)
            continue
        for m in data.get("markets", []) or []:
            result = m.get("result")
            if result in ("yes", "no"):
                out[m.get("ticker")] = result
    return out


def pnl_cents(row: dict, result: str) -> float:
    """Realized cents for a maker entry at the recorded resting price.

    The entry price is the price of the SIDE entered: a YES entry settles
    at 100c when the market resolves YES, a NO entry at 100c when it
    resolves NO. A losing side settles at 0c, so a loss costs the entry
    price (plus the recorded fee).
    """
    entry = row.get("entry_price_cents")
    if not isinstance(entry, (int, float)) or entry <= 0:
        return 0.0
    side = row.get("side")
    if side not in ("yes", "no"):
        return 0.0
    fee = row.get("fee") or 0.0
    try:
        fee_c = float(fee) * 100.0
    except (TypeError, ValueError):
        fee_c = 0.0
    settle = 100.0 if result == side else 0.0
    return settle - float(entry) - fee_c


def bucket_of(z) -> str:
    if not isinstance(z, (int, float)):
        return "unknown"
    for name, test in Z_BUCKETS:
        if test(z):
            return name
    return "unknown"


def replay(rows: list, settlements: dict, floor: float | None = None) -> dict:
    """Aggregate the counterfactual over the ANALYZED population.

    floor=None: every row. floor=<value>: the population that floor would
    BLOCK (z < floor) and, as the decision-relevant flip side, the
    population it would ADMIT (z >= floor).
    """
    buckets = defaultdict(lambda: {"n": 0, "wins": 0, "losses": 0,
                                   "unsettled": 0, "net_cents": 0.0})

    def _blank():
        return {"n": 0, "wins": 0, "losses": 0, "unsettled": 0, "net_cents": 0.0}

    blocked, admitted = _blank(), _blank()

    def _tally(row, agg_list):
        z = row.get("cushion_z")
        b = buckets[bucket_of(z)]
        result = settlements.get(row.get("ticker"))
        for agg in agg_list:
            agg["n"] += 1
        if result is None:
            for agg in agg_list:
                agg["unsettled"] += 1
            return
        pnl = pnl_cents(row, result)
        won = (result == "yes" and row.get("side") == "yes") or \
              (result == "no" and row.get("side") == "no")
        for agg in agg_list:
            if won:
                agg["wins"] += 1
            else:
                agg["losses"] += 1
            agg["net_cents"] += pnl

    for row in rows:
        if floor is None:
            _tally(row, (blocked, buckets[bucket_of(row.get("cushion_z"))]))
            continue
        z = row.get("cushion_z")
        if not isinstance(z, (int, float)):
            continue
        if z < floor:
            _tally(row, (blocked, buckets[bucket_of(z)]))
        else:
            _tally(row, (admitted,))

    return {"blocked_by_floor": blocked if floor is not None else None,
            "admitted_by_floor": admitted if floor is not None else None,
            "analyzed": blocked, "buckets": dict(buckets), "floor": floor}


def wilson(wins: int, settled: int, z: float = 1.959964) -> tuple | None:
    """Wilson score interval on a win rate - the honest reading (ledger 252):
    every per-bucket rate carries its N and an interval; Wald collapses at
    small n and near 0/1."""
    if settled <= 0:
        return None
    p = wins / settled
    den = 1.0 + z * z / settled
    centre = (p + z * z / (2 * settled)) / den
    half = z * ((p * (1 - p) / settled + z * z / (4 * settled * settled)) ** 0.5) / den
    lo, hi = max(0.0, centre - half), min(1.0, centre + half)
    if wins == 0:
        lo = 0.0
    if wins == settled:
        hi = 1.0
    return lo, hi


def report(res: dict, out_path: str | None) -> str:
    lines = ["# Counterfactual replay report", ""]
    if res.get("floor") is not None:
        lines.append(f"Floor under test: GATES_MIN_CUSHION_Z = {res['floor']}")
        for label, key in (("BLOCKS", "blocked_by_floor"), ("ADMITS", "admitted_by_floor")):
            b = res[key]
            settled = b["wins"] + b["losses"]
            lines.append(f"Population the floor {label}: {b['n']} rows, {settled} settled "
                         f"({b['wins']}W/{b['losses']}L), {b['unsettled']} unsettled")
            if settled:
                w = wilson(b["wins"], settled)
                lines.append(f"  win rate {b['wins'] / settled * 100:.1f}% "
                             f"(Wilson95 [{w[0] * 100:.1f}%, {w[1] * 100:.1f}%]), "
                             f"net {b['net_cents']:.0f}c, mean {b['net_cents'] / settled:.2f}c per settled candidate")
    t = res["analyzed"]
    settled = t["wins"] + t["losses"]
    lines += ["", "## All candidates by z-bucket", "",
              "| bucket | rows | settled (W/L) | unsettled | net cents | mean cents | win rate Wilson95 |",
              "|---|---|---|---|---|---|---|"]
    for name, _ in Z_BUCKETS + [("unknown", None)]:
        b = res["buckets"].get(name)
        if not b:
            continue
        s = b["wins"] + b["losses"]
        mean = f"{b['net_cents'] / s:.2f}" if s else "-"
        w = wilson(b["wins"], s)
        wr = f"[{w[0] * 100:.1f}%, {w[1] * 100:.1f}%]" if w else "-"
        lines.append(f"| {name} | {b['n']} | {b['wins']}/{b['losses']} | "
                     f"{b['unsettled']} | {b['net_cents']:.0f} | {mean} | {wr} |")
    lines += ["", f"TOTAL: {t['n']} rows, {settled} settled "
              f"({t['wins']}W/{t['losses']}L), net {t['net_cents']:.0f}c", "",
              "CAVEAT (structural): settlement outcomes of recorded entry prices, NOT fills -",
              "the winner's-curse haircut on the fills that occur is unmeasured here, so",
              "these numbers are an UPPER BOUND on the realisable counterfactual.", ""]
    text = "\n".join(lines)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
    return text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--log", default=DEFAULT_LOG)
    ap.add_argument("--floor", type=float, default=None,
                    help="report the population this floor would block (z < floor)")
    ap.add_argument("--out", default=None, help="write the markdown report here")
    ap.add_argument("--json", dest="json_out", default=None,
                    help="write the raw aggregates as JSON")
    ap.add_argument("--limit", type=int, default=0, help="cap rows (0 = all)")
    a = ap.parse_args(argv)

    rows = read_rows(a.log)
    if a.limit:
        rows = rows[:a.limit]
    if not rows:
        print(f"no rows read from {a.log}", file=sys.stderr)
        return 1
    tickers = sorted({r["ticker"] for r in rows if r.get("ticker")})
    settlements = fetch_settlements(tickers)
    res = replay(rows, settlements, floor=a.floor)
    print(report(res, a.out))
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2, default=str)
    print(f"settlement join: {len(settlements)}/{len(tickers)} tickers resolved "
          f"from the venue's public records", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())