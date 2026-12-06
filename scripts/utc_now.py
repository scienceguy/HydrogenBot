#!/usr/bin/env python3
"""The one authoritative clock for every agent on this host.

Why this exists: two full-gate failures in the 2026-12-05 gate run were
clock-dependent (a market was rejected by the risk cap instead of the staleness
guard because the wall clock had moved on), and concurrent lanes had no shared
time reference - each guessed. Every agent (Orchestrator and subagent) runs this
and quotes its output instead of assuming the date.

    python scripts/utc_now.py            # the reference line
    python scripts/utc_now.py --json     # machine-readable

Outputs, all UTC unless marked:
  iso       ISO-8601 with seconds - the unambiguous instant
  epoch_s   unix seconds (the form the repo's *_ts fields use)
  epoch_ms  unix milliseconds (the form the venue feeds use)
  et        US/Eastern wall clock - the venue's funding times (00:00/08:00/16:00
            ET) and its reward payout run (~06:00 ET) are quoted in ET
  utc_day   the UTC date - the risk manager's daily P&L window rolls at 00:00 UTC
  to_midnight_s seconds until the next UTC midnight - the daily-reset boundary
            every daily test depends on
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone


def snapshot() -> dict:
    now = time.time()
    utc = datetime.fromtimestamp(now, tz=timezone.utc)
    # US/Eastern without a zoneinfo dependency in the output path: the venue
    # quotes ET, and this host is UTC. Offset is derived, never hardcoded.
    try:
        from zoneinfo import ZoneInfo
        et = datetime.fromtimestamp(now, tz=ZoneInfo("America/New_York"))
        et_str = et.strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        et_str = "unavailable"
    midnight = (utc.replace(hour=0, minute=0, second=0, microsecond=0)
                .timestamp() + 86400.0)
    return {
        "iso": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "epoch_s": int(now),
        "epoch_ms": int(now * 1000),
        "et": et_str,
        "utc_day": utc.strftime("%Y-%m-%d"),
        "to_midnight_s": int(round(midnight - now)),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="The authoritative UTC clock.")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()
    snap = snapshot()
    if args.json:
        print(json.dumps(snap, sort_keys=True))
        return 0
    print("UTC_NOW iso=%(iso)s epoch_s=%(epoch_s)d epoch_ms=%(epoch_ms)d "
          "et=%(et)s utc_day=%(utc_day)s to_midnight_s=%(to_midnight_s)d" % snap)
    return 0


if __name__ == "__main__":
    sys.exit(main())