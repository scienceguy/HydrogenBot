#!/usr/bin/env python3
"""Watch the Kalshi liquidity-incentive surface for a crypto-15m program.

Delta's queued named signal (NEXT_SIGNALS.md): a maker thesis needs a reward
program to quote into, and as of 2026-12-04 ZERO programs exist for the crypto
15M series - the maker path is fee-only, which is exactly why taker-at-ask was
negative. One program appearing on those series changes the thesis, so the
surface is watched and every observation is recorded, not just the first.

Read-only, no auth, no orders: one public GET of
/trade-api/v2/incentive_programs?status=active&type=liquidity (paginated), plus
a match check against the crypto 15M watchlist below. Each observation appends
ONE json line to /tmp/opencode/collected/kalshi_incentives/program_watch.jsonl
{ts, total_programs, matched, matched_tickers, reward_per_day_usd} so the
zero-or-not history is durable evidence rather than a live-only status.

Exit 0 always. The observation is the product; an appearance of a watchlist
program prints {"alert": true, ...} so a jobs row can raise it, and stdout is
ONE json object either way.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://external-api.kalshi.com/trade-api/v2"
ENDPOINT = BASE + "/incentive_programs"
DEFAULT_OUT = "/tmp/opencode/collected/kalshi_incentives/program_watch.jsonl"

# The series a program would have to be on to change our maker thesis. The
# LOG-HORIZON event/max/min series are NOT in this watchlist on purpose: those
# already carry programs (see scripts/lip_programs.py's daily surface) and are
# a different family (Alpha's queued LIP round).
WATCH_SERIES = ("KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M",
                "KXBNB15M", "KXHYPE15M")


def fetch(params):
    """One GET, parsed. A failure is loud: an unreadable surface is not a zero."""
    url = ENDPOINT + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={
        "User-Agent": "hydrogenbot-incentive-monitor/1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError("HTTP %d: %s" % (
            e.code, e.read().decode("utf-8", "ignore")[:200]))


def programs(fetcher=fetch, pages=50):
    """Every active liquidity program (paginated next_cursor)."""
    rows, cursor = [], None
    for _ in range(pages):
        params = {"status": "active", "type": "liquidity", "limit": 10000}
        if cursor:
            params["cursor"] = cursor
        page = fetcher(params) or {}
        rows.extend(page.get("incentive_programs") or [])
        cursor = page.get("next_cursor") or ""
        if not cursor:
            return rows
    return rows


def match(text):
    """The watchlist series a program's tickers put it on, or None."""
    text = (text or "").upper()
    for series in WATCH_SERIES:
        if series in text:
            return series
    return None


def observe(fetcher=fetch, now=None):
    """One observation dict; raises on an unreadable surface."""
    now = time.time() if now is None else now
    rows = programs(fetcher)
    hits = []
    for p in rows:
        series = match(p.get("series_ticker"))
        series = series or match(p.get("market_ticker"))
        series = series or match(p.get("event_ticker"))
        if series:
            hits.append({"series": series,
                         "market_ticker": p.get("market_ticker"),
                         "series_ticker": p.get("series_ticker"),
                         "period_reward": p.get("period_reward"),
                         "target_size_fp": p.get("target_size_fp")})
    doc = {
        "ts": int(now),
        "total_programs": len(rows),
        "watchlist": list(WATCH_SERIES),
        "matched": len(hits),
        "matched_tickers": [h["market_ticker"] for h in hits],
        "programs": hits,
    }
    doc["alert"] = bool(hits)
    if hits:
        doc["reason"] = ("INCRYPTO15M %d incentive program(s) on the crypto "
                         "15M watchlist" % len(hits))
    return doc


def run(now=None, fetcher=fetch, out_path=DEFAULT_OUT):
    """Observe and append the observation to the durable log (never deleted)."""
    doc = observe(fetcher=fetcher, now=now)
    if out_path:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "a") as f:
            f.write(json.dumps(doc, sort_keys=True) + "\n")
    return doc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=DEFAULT_OUT,
                    help="append observations here ('-' for stdout only)")
    args = ap.parse_args(argv)
    try:
        doc = run(out_path=None if args.out == "-" else args.out)
    except Exception as exc:
        print(json.dumps({"alert": True, "job": "incentive-monitor",
                          "error": "UNREADABLE %s" % exc}))
        return 1
    print(json.dumps(dict(doc, job="incentive-monitor"), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())