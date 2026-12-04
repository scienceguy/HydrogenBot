"""Honest queue-validated maker fill simulation for recorded Kalshi 15m BTC data.

Standing verdicts this module enforces:
  1. Touch-fill assumptions are BANNED. A price touch is not a fill. A resting
     maker buy fills only when cumulative VERIFIED aggressive volume recorded
     at price <= our limit STRICTLY EXCEEDS queue-ahead (Q_ahead) plus order
     size. Nothing else implies a fill.
  2. Placeholder/synthetic queue models are rejected. Q_ahead comes only from
     the recorded best-bid SIZE at placement (t0); execution evidence comes
     only from recorded trade prints. No queue constants, no synthetic prints,
     no interpolated gaps: missing data means no fill.
  3. Samples come only from the live rotated capture under
     /tmp/opencode/collected (live .jsonl, its .1 rotation, and .zst archives).

CANCELLATION ATTRIBUTION ASSUMPTION (conservative): a recorded best-bid SIZE
DECREASE at our level that is NOT explained by prints is attributed to
cancellations BEHIND our position in the FIFO queue. Such decreases therefore
do NOT advance us and do NOT decrement Q_ahead. Only verified prints advance
the queue. Consequence: the simulator under-reports fill probability and
over-reports time-to-fill; it never manufactures a fill.

Queue mechanics:
  - Placement t0 = first recorded book event where the target-side (yes) bid
    sits in the configured band and time-to-expiry >= tte_min.
  - Q_ahead = recorded best-bid SIZE at t0.
  - The order joins the queue only after an ack-latency delta (default 20 ms,
    override with env HONEST_FILL_ACK_LATENCY_MS). Prints (and book updates)
    before t0 + ack are not ours to consume.
  - A print consumes min(size, Q_ahead) only at yes-equivalent price <= limit.
    Yes-equivalent price of a "no"-side print is 100 - price (buying NO at
    100-p is selling YES at p).
  - Fill at the print where cumulative aggressive volume > Q_ahead + size.

Markouts are measured against (a) mid = (bid+ask)/2, (b) microprice in the
repo's vwm form (tools.microstructure_features.compute_vwm_and_obi top level),
at +1s/+5s/+30s/+60s and hold-to-expiry. Hold-to-expiry payout uses the public
market result (GET /trade-api/v2/markets/{ticker}, result yes/no), called
sequentially ~0.1s apart. Fills are classified INFORMED_SWEEP when the mid
moves against the long-yes position by >= 1 tick within 1s of the fill, else
NOISE (UNKNOWN when no +1s snapshot exists).

Read-only: no orders, no live execution, no venue writes.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ACK_ENV = "HONEST_FILL_ACK_LATENCY_MS"
DEFAULT_ACK_MS = 20.0
DEFAULT_BAND = (70.0, 85.0)      # cents, inclusive
DEFAULT_TTE_MIN = 120.0          # seconds to expiry at entry
DEFAULT_ORDER_SIZE = 25.0        # contracts
HORIZONS_S = (1.0, 5.0, 30.0, 60.0)
KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2/markets/"
TICK_ET = ZoneInfo("America/New_York")
try:  # house vwm/microprice form; inline fallback keeps this module standalone
    from tools.microstructure_features import compute_vwm_and_obi as _VWM_FN
except Exception:  # pragma: no cover - numpy/import issues
    _VWM_FN = None
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}
TICKER_RE = re.compile(
    r"^KX[A-Z0-9]+15M-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})-\d{2}$")


def ack_latency_ms(env=None):
    """Ack-latency delta in ms; env override, default 20ms."""
    raw = (env or os.environ).get(ACK_ENV)
    if raw is None or raw == "":
        return DEFAULT_ACK_MS
    try:
        v = float(raw)
    except ValueError:
        return DEFAULT_ACK_MS
    return v if v >= 0 else DEFAULT_ACK_MS


def expiry_ms_from_ticker(ticker):
    """Expiry epoch-ms parsed from a KX<ASSET>15M ticker (ticker time is ET).

    Every 15-minute series shares this shape (KXBTC15M, KXETH15M, KXXRP15M...),
    so a KXBTC15M-only regex silently dropped every other series' rows.
    """
    m = TICKER_RE.match(ticker or "")
    if not m:
        return None
    yy, mon, dd, hh, mm = m.groups()
    mo = MONTHS.get(mon)
    if mo is None:
        return None
    try:
        dt = datetime(2000 + int(yy), mo, int(dd), int(hh), int(mm),
                      tzinfo=TICK_ET)
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _iter_rows(paths):
    """Yield JSON rows from .jsonl and .zst (zstd -dc) paths, read-only."""
    for path in sorted(glob.glob(paths) if isinstance(paths, str) else paths):
        if not os.path.exists(path):
            continue
        if path.endswith(".zst"):
            with subprocess.Popen(["zstd", "-dc", path], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as z:
                for line in z.stdout:
                    yield line
        else:
            with open(path, "rb") as f:
                for line in f:
                    yield line


def _row(line):
    try:
        r = json.loads(line)
    except Exception:
        return None
    return r if isinstance(r, dict) else None


def load_book(paths):
    """{ticker: [(ts_ms, bid_c, bid_sz, ask_c, ask_sz)]} sorted by ts.

    Rows with a null bid or null bid size stay in the series (they mark no
    recorded depth) but can never become an entry: missing data means no fill.
    """
    out = {}
    for path in paths if isinstance(paths, (list, tuple)) else [paths]:
        for line in _iter_rows(path):
            r = _row(line)
            if not r or r.get("ticker") is None:
                continue
            bid, ask = r.get("yes_bid"), r.get("yes_ask")
            if bid is None:
                bid = r.get("bid_l1")
            if ask is None:
                ask = r.get("ask_l1")
            bsz, asz = r.get("yes_bid_size"), r.get("yes_ask_size")
            if bsz is None:
                bsz = r.get("bid_s1")
            if asz is None:
                asz = r.get("ask_s1")
            ts = r.get("ts")
            if ts is None or bid is None or bsz is None:
                continue
            ts = int(round(float(ts) * (1 if ts > 1e11 else 1000)))
            out.setdefault(r["ticker"], []).append(
                (ts, float(bid), float(bsz),
                 None if ask is None else float(ask),
                 None if asz is None else float(asz)))
    for t in out:
        out[t].sort(key=lambda e: e[0])
    return out


def load_trades(paths):
    """{ticker: [(ts_ms, yes_equiv_price_c, size)]} sorted by ts.

    Rows missing price, size or side are dropped: no evidence, no fill.
    """
    out = {}
    for path in paths if isinstance(paths, (list, tuple)) else [paths]:
        for line in _iter_rows(path):
            r = _row(line)
            if not r or r.get("ticker") is None:
                continue
            price, size, side = r.get("price"), r.get("size"), r.get("side")
            if price is None or size is None or side is None:
                continue
            price = float(price)
            yep = price if str(side).lower() == "yes" else 100.0 - price
            ts = r.get("ts")
            if ts is None:
                continue
            ts = int(round(float(ts) * (1 if ts > 1e11 else 1000)))
            out.setdefault(r["ticker"], []).append((ts, yep, float(size)))
    for t in out:
        out[t].sort(key=lambda e: e[0])
    return out


def find_entry(events, ticker, band=DEFAULT_BAND, tte_min=DEFAULT_TTE_MIN):
    """First qualifying placement: in-band yes bid, tte >= tte_min, depth > 0.

    Returns (idx, limit_c, queue_ahead, t0_ms) or None.
    """
    exp = expiry_ms_from_ticker(ticker)
    if exp is None:
        return None
    lo, hi = band
    for i, (ts, bid, bsz, _ask, _asz) in enumerate(events):
        if bid < lo or bid > hi:
            continue
        if (exp - ts) / 1000.0 < tte_min:
            continue
        if bsz <= 0:
            continue  # no recorded queue depth -> missing data -> no fill
        return i, bid, bsz, ts
    return None


def _mid_micro(bid, bsz, ask, asz):
    """(mid, microprice) in the repo vwm form; None side -> (None, None)."""
    if bid is None or ask is None or bsz is None or asz is None:
        return None, None
    mid = 0.5 * (bid + ask)
    denom = bsz + asz
    if denom <= 0:
        return mid, mid
    if _VWM_FN is not None:
        try:
            return mid, _VWM_FN([bid], [bsz], [ask], [asz])[0]
        except Exception:
            pass
    micro = ((bid * asz) + (ask * bsz)) / denom
    return mid, micro


def attribute_book_decrease(q_ahead, old_sz, new_sz, printed_vol):
    """Rule (b): unexplained best-bid-size decreases never advance us.

    Returns (q_ahead_unchanged, 0.0, "behind"). The decrease is attributed to
    cancellations behind our position in the FIFO queue, so it is not charged
    against Q_ahead. Only verified prints (rule (a)) advance the queue.
    """
    del old_sz, new_sz, printed_vol
    return q_ahead, 0.0, "behind"


def fetch_market_result(ticker, timeout=15.0):
    """Public settlement result for a ticker: 'yes', 'no', or None."""
    url = KALSHI_API + ticker
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    res = (body or {}).get("market", {}).get("result")
    return res if res in ("yes", "no") else None


def simulate_entry(ticker, events, trades, entry, order_size=DEFAULT_ORDER_SIZE,
                   ack_ms=None, fetch=None):
    """Queue-validated simulation of one resting maker buy at the posted bid.

    events: sorted [(ts_ms, bid_c, bid_sz, ask_c, ask_sz)] for the ticker.
    trades: sorted [(ts_ms, yes_equiv_price_c, size)] for the ticker.
    entry:  (idx, limit_c, queue_ahead, t0_ms) from find_entry.
    Returns one result dict; filled is True only on verified consumption.
    """
    idx, limit, q0, t0 = entry
    ack = ack_latency_ms() if ack_ms is None else float(ack_ms)
    t_enter = t0 + ack
    exp = expiry_ms_from_ticker(ticker)
    row = {
        "ticker": ticker, "entry_ts_ms": t0, "ack_ms": ack,
        "tte_at_entry_s": None if exp is None else round((exp - t0) / 1000.0, 3),
        "entry_price_c": limit, "order_size": float(order_size),
        "queue_ahead": q0, "filled": False, "fill_ts_ms": None,
        "fill_price_c": None, "consumed_at_fill": None,
        "fill_class": None, "expiry_payout_c": None, "expiry_pnl_c": None,
        "result": None,
    }
    for h in HORIZONS_S:
        row["mid_markout_%gs_c" % h] = None
        row["micro_markout_%gs_c" % h] = None
        row["mid_ref_%gs_c" % h] = None
        row["micro_ref_%gs_c" % h] = None

    # --- queue: only verified prints at yes-equiv price <= limit advance us ---
    vol = 0.0
    fill_ts = None
    for ts, price, size in trades:
        if exp is not None and ts >= exp:
            break  # our resting order settles at expiry; later prints are not ours
        if ts < t_enter:
            continue  # before we even joined the queue (ack latency)
        if price > limit:
            continue  # above our limit: does not touch our queue
        vol += size
        if vol > q0 + order_size:
            fill_ts = ts
            break
    if fill_ts is None:
        row["consumed_at_fill"] = round(vol, 4)
        return row
    row["filled"] = True
    row["fill_ts_ms"] = fill_ts
    row["fill_price_c"] = limit
    row["consumed_at_fill"] = round(min(vol, q0 + order_size), 4)

    # --- reference prices after the fill ---
    refs = {}
    for ts, bid, bsz, ask, asz in events[idx:]:
        if ts < fill_ts:
            continue
        mm = _mid_micro(bid, bsz, ask, asz)
        for h in HORIZONS_S:
            if h not in refs and ts >= fill_ts + h * 1000.0:
                refs[h] = mm
    mid_fill = None
    micro_fill = None
    for ts, bid, bsz, ask, asz in events[idx:]:
        if ts >= fill_ts:
            mid_fill, micro_fill = _mid_micro(bid, bsz, ask, asz)
            break
    for h in HORIZONS_S:
        mm = refs.get(h)
        if mm is None or mid_fill is None:
            continue
        row["mid_ref_%gs_c" % h] = None if mm[0] is None else round(mm[0], 4)
        row["micro_ref_%gs_c" % h] = None if mm[1] is None else round(mm[1], 4)
        row["mid_markout_%gs_c" % h] = (
            None if mm[0] is None else round(mm[0] - mid_fill, 4))
        row["micro_markout_%gs_c" % h] = (
            None if mm[1] is None else round(mm[1] - micro_fill, 4))

    # --- informed sweep vs noise: mid moved against us >= 1 tick within 1s ---
    one = refs.get(1.0)
    if one is None or one[0] is None or mid_fill is None:
        row["fill_class"] = "unknown"
    elif one[0] - mid_fill <= -1.0:
        row["fill_class"] = "informed_sweep"
    else:
        row["fill_class"] = "noise"

    # --- hold-to-expiry payout from the public market result ---
    if fetch is not None:
        res = fetch(ticker)
        row["result"] = res
        if res in ("yes", "no"):
            payout = 100.0 if res == "yes" else 0.0
            row["expiry_payout_c"] = payout
            row["expiry_pnl_c"] = round(payout - limit, 4)
    return row


def decay_curve(rows):
    """Adverse-selection decay: mean markout by horizon, split by fill class."""
    out = {}
    for cls in ("informed_sweep", "noise", "unknown"):
        sel = [r for r in rows if r["filled"] and r["fill_class"] == cls]
        if not sel:
            continue
        curve = {"n": len(sel)}
        for h in HORIZONS_S:
            mids = [r["mid_markout_%gs_c" % h] for r in sel
                    if r["mid_markout_%gs_c" % h] is not None]
            micros = [r["micro_markout_%gs_c" % h] for r in sel
                      if r["micro_markout_%gs_c" % h] is not None]
            curve["mid_%gs_c" % h] = (round(sum(mids) / len(mids), 4)
                                      if mids else None)
            curve["micro_%gs_c" % h] = (round(sum(micros) / len(micros), 4)
                                        if micros else None)
            curve["n_%gs" % h] = len(mids)
        pnls = [r["expiry_pnl_c"] for r in sel if r["expiry_pnl_c"] is not None]
        curve["hold_expiry_mean_pnl_c"] = (
            round(sum(pnls) / len(pnls), 4) if pnls else None)
        curve["hold_expiry_n"] = len(pnls)
        out[cls] = curve
    return out


def run(book_paths, trade_paths, band=DEFAULT_BAND, tte_min=DEFAULT_TTE_MIN,
        order_size=DEFAULT_ORDER_SIZE, ack_ms=None, fetch_results=True,
        api_sleep=0.1, verbose=False):
    """Simulate one honest resting entry per ticker with recorded depth."""
    books = load_book(book_paths)
    trades = load_trades(trade_paths)
    fetch = fetch_market_result if fetch_results else None
    rows, entries, fills = [], 0, 0
    for ticker in sorted(books):
        events = books[ticker]
        entry = find_entry(events, ticker, band, tte_min)
        if entry is None:
            if verbose:
                print("skip (no qualifying entry): %s" % ticker)
            continue
        entries += 1
        row = simulate_entry(ticker, events, trades.get(ticker, []), entry,
                             order_size=order_size, ack_ms=ack_ms, fetch=fetch)
        if fetch and row["filled"]:
            time.sleep(api_sleep)  # sequential ~0.1s between result lookups
        rows.append(row)
        if row["filled"]:
            fills += 1
    summary = {
        "markets_scanned": len(books),
        "entries_simulated": entries,
        "fills": fills,
        "fill_rate": round(fills / entries, 4) if entries else None,
        "informed_sweep": sum(1 for r in rows
                              if r["fill_class"] == "informed_sweep"),
        "noise": sum(1 for r in rows if r["fill_class"] == "noise"),
        "class_unknown": sum(1 for r in rows if r["fill_class"] == "unknown"),
        "acked_latency_ms": ack_ms,
        "band_c": [band[0], band[1]],
        "tte_min_s": tte_min,
        "order_size": order_size,
        "decay_curve": decay_curve(rows),
    }
    return rows, summary


DEFAULT_BOOK = "/tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl"
DEFAULT_TRADES = "/tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--book", action="append", default=None,
                   help="book .jsonl/.zst path (repeatable)")
    p.add_argument("--trades", action="append", default=None,
                   help="trade .jsonl/.zst path (repeatable)")
    p.add_argument("--band", default="%g-%g" % DEFAULT_BAND,
                   help="target-side price band in cents, e.g. 70-85")
    p.add_argument("--tte-min", type=float, default=DEFAULT_TTE_MIN)
    p.add_argument("--order-size", type=float, default=DEFAULT_ORDER_SIZE)
    p.add_argument("--ack-ms", type=float, default=None,
                   help="ack latency ms (default: env %s or %g)"
                        % (ACK_ENV, DEFAULT_ACK_MS))
    p.add_argument("--no-network", action="store_true",
                   help="skip hold-to-expiry result lookups")
    p.add_argument("--json", default=None, help="write rows/summary JSON here")
    a = p.parse_args(argv)
    lo, hi = (float(x) for x in a.band.replace(" ", "").split("-"))
    rows, summary = run(a.book or [DEFAULT_BOOK], a.trades or [DEFAULT_TRADES],
                        band=(lo, hi), tte_min=a.tte_min,
                        order_size=a.order_size, ack_ms=a.ack_ms,
                        fetch_results=not a.no_network)
    print(json.dumps(summary, indent=2, sort_keys=True))
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"summary": summary, "rows": rows}, f, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
