#!/usr/bin/env python3
"""S-5 accountability check: the measured 429 share of the poly /bbo call site.

WHY THIS EXISTS (measured, 2026-12-06): the live poly unit's own 3h journal
showed 4,287 HTTP 200 against 2,002 HTTP 429 = 31.8% of
polymarket_us_client.get_market_book's requests rate-limited, across 469
distinct ladder slugs, while the venue's published cap is 20 req/s PER IP
(docs.polymarket.us/trader-guide/rate-limits) and its docs name "requesting the
same unchanged data repeatedly" as an abuse pattern. S-5 (the strike-cushion
prune, poly_us_trader._prune_ladder_outside_cushion) removes those CALLS; this
script is the check that keeps the change accountable to that 31.8% number by
re-measuring the same ratio over a comparable window.

Usage (any window journalctl accepts):
    python tools/poly_bbo_429_check.py --since '-3 hours'
    python tools/poly_bbo_429_check.py --since '-3 hours' --journal FILE
    python tools/poly_bbo_429_check.py --since '-3 hours' --budget 40

It reads the unit journal (read-only), counts every /bbo and /book request and
its status, and reports the share, the distinct-slug count, the cycle count and
the requests per cycle. It never contacts the venue.
"""

import argparse
import json
import os
import re
import subprocess
import sys

DEFAULT_UNIT = "hydrogenbot-poly-us-dry.service"
DEFAULT_STATE = "/var/lib/hydrogenbot/poly_us/poly_us_state.json"
# The httpx log line: GET <url> "HTTP/1.1 <code> <reason>"
_LINE = re.compile(r'GET (?P<url>\S+) "HTTP/[0-9.]+ (?P<code>\d{3}) ')
_SLUG = re.compile(r"/v1/markets/(?P<slug>[^/]+)/(?:bbo|book)")


def _read_journal(args) -> list:
    if args.journal:
        with open(args.journal, "r", encoding="utf-8", errors="replace") as fh:
            return fh.readlines()
    cmd = ["journalctl", "-u", args.unit, "--since", args.since, "--no-pager"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        sys.exit("journalctl not found; pass --journal FILE instead")
    if out.returncode != 0:
        sys.exit("journalctl failed (%d): %s" % (out.returncode, out.stderr.strip()))
    return out.stdout.splitlines(keepends=True)


def _funnel_from_state(path: str) -> dict:
    """The S-5 funnel the trader persists in state, when the unit has run it."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        return state.get("ladder_funnel") or {}
    except Exception:
        return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", default="-3 hours", help="journal window (default: -3 hours)")
    ap.add_argument("--unit", default=DEFAULT_UNIT)
    ap.add_argument("--journal", default=None, help="read a captured journal/log file instead")
    ap.add_argument("--state", default=DEFAULT_STATE, help="unit state file for the funnel")
    ap.add_argument("--budget", type=int, default=40,
                    help="PM_REQUEST_BUDGET_PER_CYCLE reference for the verdict")
    args = ap.parse_args()

    lines = _read_journal(args)
    requests = oks = throttled = 0
    slugs = {}
    cycles = 0
    for line in lines:
        m = _LINE.search(line)
        if not m:
            if "PolyUS Cycle:" in line:
                cycles += 1
            continue
        url, code = m.group("url"), int(m.group("code"))
        sm = _SLUG.search(url)
        if not sm:
            continue  # only the /bbo (and legacy /book) call site is S-5's target
        requests += 1
        if code == 200:
            oks += 1
        elif code == 429:
            throttled += 1
        per_slug = slugs.setdefault(sm.group("slug"), [0, 0])
        if code == 200:
            per_slug[0] += 1
        elif code == 429:
            per_slug[1] += 1

    share = (100.0 * throttled / requests) if requests else 0.0
    per_cycle = (requests / cycles) if cycles else 0.0
    funnel = _funnel_from_state(args.state)
    worst = sorted(slugs.items(), key=lambda kv: kv[1][1], reverse=True)[:5]

    print("S-5 bbo 429 check  window=%s unit=%s" % (args.since, args.unit))
    print("  bbo requests          : %d" % requests)
    print("  HTTP 200              : %d" % oks)
    print("  HTTP 429              : %d" % throttled)
    print("  429 share             : %.1f%%  (S-5 baseline 2026-12-06: 31.8%%)" % share)
    print("  distinct slugs polled : %d" % len(slugs))
    print("  cycles in window      : %d" % cycles)
    print("  bbo requests / cycle  : %.1f  (budget %d)" % (per_cycle, args.budget))
    if worst:
        print("  most-throttled slugs  :")
        for slug, (ok, bad) in worst:
            print("    %-46s 200=%d 429=%d" % (slug, ok, bad))
    if funnel:
        print("  S-5 funnel (unit state):")
        for key in ("rows_in", "with_strike", "modelable", "inside_cushion",
                    "pruned", "cushion_sigma", "sigma"):
            if key in funnel:
                print("    %-16s: %s" % (key, funnel[key]))
        pruned = funnel.get("pruned") or 0
        rows_in = funnel.get("rows_in") or 0
        if rows_in:
            print("    pruned share      : %.1f%% of discovered rows"
                  % (100.0 * pruned / rows_in))
    else:
        print("  S-5 funnel           : not present (unit has not run the prune)")
    if requests and share >= 20.0:
        print("  VERDICT: the bbo call site is still being throttled at %.1f%%"
              % share)
        return 1
    print("  VERDICT: 429 share below the 20%% alert line")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())