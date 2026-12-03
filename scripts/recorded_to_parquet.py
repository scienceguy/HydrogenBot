#!/usr/bin/env python3
"""Convert recorded live-capture JSONL from both venues into the canonical L2
Parquet schema that tools/sweep_harness.py ingests via --parquet-glob.

Sources (all recorded, no fetching except authoritative Poly US settlements):
- /tmp/opencode/collected/settlement/2026-12-0*.jsonl
    record_type=quote      -> Kalshi BBO (yes/no bid/ask) + brti_value (spot)
    record_type=settlement -> per-ticker result (yes|no) for outcomes
- /tmp/opencode/collected/poly_us/alpha2_poly_us_extended.jsonl
    Poly US book snapshots: ladder bids/offers (px, qty), bestBid/Ask,
    price_to_beat (strike), close_time, horizon; spot joined from the nearest
    Kalshi brti_value quote within SPOT_JOIN_TOLERANCE_S (both venues settle
    on CF Benchmarks BRTI, so the index is the same underlying).
- Poly US outcomes: GET gateway.polymarket.us/v1/markets/{slug}/settlement
    (public, authoritative), fetched only for slugs present in the book data.

Real data only: rows without a recorded spot, strike, outcome, or positive
time-to-expiry are dropped, never imputed.
"""
import glob
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

SETTLEMENT_GLOB = "/tmp/opencode/collected/settlement/2026-12-0*.jsonl"
POLY_JSONL = "/tmp/opencode/collected/poly_us/alpha2_poly_us_extended.jsonl"
OUT_DIR = Path("/tmp/opencode/HydrogenBot/artifacts")
SPOT_JOIN_TOLERANCE_S = 10.0
SETTLE_ENDPOINT = "https://gateway.polymarket.us/v1/markets/{slug}/settlement"


def iso_to_ms(s):
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def load_settlement_results():
    """ticker -> 1/0 from the recorded Kalshi settlement records."""
    out = {}
    for path in sorted(glob.glob(SETTLEMENT_GLOB)):
        for line in open(path):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("record_type") != "settlement":
                continue
            res = str(r.get("result") or "").strip().lower()
            if res in ("yes", "no"):
                out[r.get("ticker")] = 1 if res == "yes" else 0
    return out


def load_kalshi_spot_quotes():
    """Sorted [(recv_ts_s, brti_value)] from recorded quote records."""
    pts = []
    for path in sorted(glob.glob(SETTLEMENT_GLOB)):
        for line in open(path):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("record_type") != "quote":
                continue
            brti = r.get("brti_value")
            ts = r.get("recv_ts")
            if brti is None or ts is None:
                continue
            try:
                pts.append((float(ts), float(brti)))
            except (TypeError, ValueError):
                continue
    pts.sort()
    return pts


def spot_at(spot_pts, ts_s):
    """Nearest recorded BRTI value within tolerance; None otherwise."""
    if not spot_pts:
        return None
    import bisect
    i = bisect.bisect_left(spot_pts, (ts_s,))
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(spot_pts):
            dt = abs(spot_pts[j][0] - ts_s)
            if best is None or dt < best[0]:
                best = (dt, spot_pts[j][1])
    if best and best[0] <= SPOT_JOIN_TOLERANCE_S:
        return best[1]
    return None


def fetch_poly_settlement(slug, cache):
    if slug in cache:
        return cache[slug]
    try:
        with urllib.request.urlopen(SETTLE_ENDPOINT.format(slug=slug), timeout=10) as resp:
            data = json.load(resp)
        val = data.get("settlement")
        cache[slug] = None if val is None else float(val)
    except Exception:
        cache[slug] = None
    time.sleep(0.06)  # stay well inside the 20 req/s public limit
    return cache[slug]


def kalshi_rows(results):
    """Quote records -> canonical rows (venue=kalshi)."""
    rows = []
    for path in sorted(glob.glob(SETTLEMENT_GLOB)):
        for line in open(path):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("record_type") != "quote":
                continue
            ticker = r.get("ticker") or ""
            outcome = results.get(ticker)
            if outcome is None:
                continue
            recv_ts = r.get("recv_ts")
            close_ts = r.get("close_ts")
            spot = r.get("brti_value")
            yb, ya = r.get("yes_bid"), r.get("yes_ask")
            if None in (recv_ts, close_ts, spot, yb, ya):
                continue
            try:
                ts_ms = int(float(recv_ts) * 1000)
                tte = float(close_ts) - float(recv_ts)
                if tte <= 0:
                    continue
                yb, ya, spot = float(yb), float(ya), float(spot)
            except (TypeError, ValueError):
                continue
            if not (0.0 < yb < 1.0 and 0.0 < ya <= 1.0):
                continue
            rows.append({
                "timestamp_ms": ts_ms, "venue": "kalshi", "market_id": ticker,
                "underlying": "BTC" if "BTC" in ticker else
                              ("ETH" if "ETH" in ticker else ticker[:2]),
                "timeframe": "15m", "yes_bid_p1": yb, "yes_ask_p1": ya,
                "yes_bid_s1": 50.0, "yes_ask_s1": 50.0,
                "spot_price": spot, "strike_price": None,
                "secs_to_expiry": round(tte, 1), "outcome": outcome,
            })
    return rows


def load_kalshi_strikes():
    """ticker -> floor_strike from the recorded Kalshi book snapshots."""
    out = {}
    p = "/tmp/opencode/collected/poly_us/alpha2_kalshi_extended.jsonl"
    try:
        with open(p) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tk = r.get("ticker")
                fs = r.get("floor_strike")
                if tk and fs is not None and tk not in out:
                    try:
                        out[tk] = float(fs)
                    except (TypeError, ValueError):
                        continue
    except FileNotFoundError:
        pass
    return out


def kalshi_strike_rows(rows, strikes):
    """Attach recorded strike; drop rows whose ticker has no recorded strike
    rather than guessing (real data only)."""
    kept = []
    for r in rows:
        s = strikes.get(r["market_id"])
        if s is None or s <= 0:
            continue
        r["strike_price"] = s
        kept.append(r)
    return kept


def poly_rows(spot_pts, settle_cache):
    """Poly US book snapshots -> canonical rows (venue=polymarket_us)."""
    rows = []
    seen_slugs = set()
    with open(POLY_JSONL) as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            book = r.get("book") or {}
            md = book.get("marketData") or {}
            slug = md.get("marketSlug") or r.get("ticker")
            close_ms = iso_to_ms(r.get("close_time"))
            recv_ms = iso_to_ms(r.get("recv_at"))
            strike = r.get("price_to_beat")
            horizon = r.get("horizon") or "15m"
            if not slug or not close_ms or not recv_ms or strike is None:
                continue
            tte = (close_ms - recv_ms) / 1000.0
            if tte <= 0:
                continue
            bids = md.get("bids") or []
            offers = md.get("offers") or []
            bb = md.get("bestBid")
            ba = md.get("bestAsk")
            try:
                strike = float(strike)
            except (TypeError, ValueError):
                continue

            def lvl(entry):
                try:
                    return float(entry.get("px", {}).get("value")), float(entry.get("qty"))
                except (AttributeError, TypeError, ValueError):
                    return None, None

            bp, bs, ap, asz = [], [], [], []
            for e in bids[:3]:
                p, q = lvl(e)
                if p is not None and q is not None:
                    bp.append(p); bs.append(q)
            for e in offers[:3]:
                p, q = lvl(e)
                if p is not None and q is not None:
                    ap.append(p); asz.append(q)
            if not bp or not ap:
                try:
                    bbv = float(bb.get("value")) if isinstance(bb, dict) else None
                    bav = float(ba.get("value")) if isinstance(ba, dict) else None
                except (TypeError, ValueError):
                    bbv = bav = None
                if bbv is None or bav is None or bbv <= 0 or bav <= 0:
                    continue
                bp, bs, ap, asz = [bbv], [50.0], [bav], [50.0]

            spot = spot_at(spot_pts, recv_ms / 1000.0)
            if spot is None:
                continue
            seen_slugs.add(slug)
            row = {
                "timestamp_ms": recv_ms, "venue": "polymarket_us", "market_id": slug,
                "underlying": str(r.get("asset") or "BTC").upper(),
                "timeframe": horizon,
                "yes_bid_p1": bp[0], "yes_bid_s1": bs[0] if bs else 50.0,
                "yes_ask_p1": ap[0], "yes_ask_s1": asz[0] if asz else 50.0,
                "yes_bid_p2": bp[1] if len(bp) > 1 else None,
                "yes_bid_s2": bs[1] if len(bs) > 1 else None,
                "yes_bid_p3": bp[2] if len(bp) > 2 else None,
                "yes_bid_s3": bs[2] if len(bs) > 2 else None,
                "spot_price": spot, "strike_price": strike,
                "secs_to_expiry": round(tte, 1), "outcome": None,
            }
            rows.append(row)

    # Authoritative outcomes for the slugs that actually produced rows.
    print(f"poly rows={len(rows)} slugs={len(seen_slugs)}; fetching settlements...")
    final = []
    for row in rows:
        slug = row["market_id"]
        settle = fetch_poly_settlement(slug, settle_cache)
        if settle is None:
            continue
        yes_won = 1 if settle >= 0.999 else (0 if settle <= 0.001 else None)
        if yes_won is None:
            continue
        row["outcome"] = yes_won
        final.append(row)
    return final


def main():
    results = load_settlement_results()
    print(f"recorded kalshi settlement results: {len(results)}")
    spot_pts = load_kalshi_spot_quotes()
    print(f"recorded brti spot points: {len(spot_pts)}")

    k_rows = kalshi_strike_rows(kalshi_rows(results), load_kalshi_strikes())
    print(f"kalshi canonical rows (strike known): {len(k_rows)}")

    settle_cache = {}
    p_rows = poly_rows(spot_pts, settle_cache)
    print(f"poly canonical rows: {len(p_rows)}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, rows in (("recorded_kalshi.parquet", k_rows),
                       ("recorded_polymarket_us.parquet", p_rows)):
        if rows:
            df = pd.DataFrame(rows)
            df.to_parquet(OUT_DIR / name, index=False)
            print(f"wrote {OUT_DIR / name}: {len(df)} rows, "
                  f"{df['market_id'].nunique()} markets, "
                  f"timeframe={sorted(df['timeframe'].unique())}")
        else:
            print(f"no rows for {name}")


if __name__ == "__main__":
    sys.exit(main())
