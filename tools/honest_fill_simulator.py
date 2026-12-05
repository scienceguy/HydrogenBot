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

CANCELLATION ATTRIBUTION BRACKET: a recorded level-size decrease of D contracts
with printed volume P advances the queue by P + phi*max(D-P, 0). The prints are
charged through the print path, so the book path attributes only the residual
phi*max(D-P, 0). phi=0 (DEFAULT) is the conservative edge: unexplained
decreases are cancellations BEHIND us and never advance the queue, so every
recorded figure is unchanged. phi=1 is the optimistic edge: every unexplained
decrease is treated as queue-consuming. phi is clamped to [0,1] and every
backtest must report the bracket [phi=0, phi=1], never a point estimate.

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


def attribute_book_decrease(q_ahead, old_sz, new_sz, printed_vol, phi=0.0):
    """Phi bracket on the queue-advance rule for a level-size decrease.

    Allocation rule: a decrease D = old-new with printed volume P advances the
    queue by P + phi*max(D-P, 0). The prints (P) are charged through the print
    path in simulate_entry, so this function returns only the residual
    cancel-attributed part phi*max(D-P, 0).

    Returns (q_ahead_after, advance, note):
      phi=0 (default): (q_ahead, 0.0, "behind") - the decrease never advances
        us, matching the conservative edge every recorded figure was built on.
      phi=1: (q_ahead - max(D-P, 0), advance, "ahead") - the optimistic edge.
    An increase (or no change) in level size never advances the queue: new
    size at our price joins behind us.
    """
    phi = min(max(float(phi), 0.0), 1.0)
    d = float(old_sz) - float(new_sz)
    if d <= 0.0:
        return q_ahead, 0.0, "behind"
    advance = phi * max(d - float(printed_vol), 0.0)
    if advance <= 0.0:
        return q_ahead, 0.0, "behind"
    return max(float(q_ahead) - advance, 0.0), round(advance, 4), "ahead"


def _level_decrease_reductions(events, idx, limit, t_enter, trades, phi):
    """[(ts, delta)] queue reductions from unexplained level-size decreases.

    Only consecutive book events whose recorded best bid is exactly our limit
    define the observed size at our level (L1 tape: away from our price the
    depth at our level is unobserved, so no decrease is attributed). Within an
    interval, printed volume at yes-equivalent price <= limit is P and the
    reduction is phi*max(D-P, 0) per attribute_book_decrease. phi=0 returns []
    immediately: the default behavior is bit-identical to no bracket at all.
    Decreases inside the ack window (before we joined the queue) are ignored.
    """
    if phi <= 0.0 or not events:
        return []
    out = []
    prev_sz, prev_ts = None, None
    ti, n = 0, len(trades)
    for ts, bid, bsz, _ask, _asz in events[idx:]:
        if ts < t_enter:
            if bid == limit:
                prev_sz, prev_ts = bsz, ts
            continue
        if bid != limit:
            prev_sz = None  # depth at our level unobserved while bid moved
            continue
        if prev_sz is not None and bsz < prev_sz:
            p = 0.0
            while ti < n and trades[ti][0] <= ts:
                if prev_ts is None or trades[ti][0] > prev_ts:
                    if trades[ti][1] <= limit:
                        p += trades[ti][2]
                ti += 1
            d = prev_sz - bsz
            advance = phi * max(d - p, 0.0)
            if advance > 0.0:
                out.append((ts, round(advance, 4)))
        prev_sz, prev_ts = bsz, ts
    return out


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
                   ack_ms=None, fetch=None, phi=0.0):
    """Queue-validated simulation of one resting maker buy at the posted bid.

    events: sorted [(ts_ms, bid_c, bid_sz, ask_c, ask_sz)] for the ticker.
    trades: sorted [(ts_ms, yes_equiv_price_c, size)] for the ticker.
    entry:  (idx, limit_c, queue_ahead, t0_ms) from find_entry.
    phi:    cancel-allocation knob in [0,1] (clamped); 0.0 (default) is the
            conservative edge and leaves every recorded figure unchanged.
    Returns one result dict; filled is True only on verified consumption.
    """
    idx, limit, q0, t0 = entry
    phi = min(max(float(phi), 0.0), 1.0)
    ack = ack_latency_ms() if ack_ms is None else float(ack_ms)
    t_enter = t0 + ack
    exp = expiry_ms_from_ticker(ticker)
    row = {
        "ticker": ticker, "entry_ts_ms": t0, "ack_ms": ack,
        "tte_at_entry_s": None if exp is None else round((exp - t0) / 1000.0, 3),
        "entry_price_c": limit, "order_size": float(order_size),
        "queue_ahead": q0, "phi": phi,
        "filled": False, "fill_ts_ms": None,
        "fill_price_c": None, "consumed_at_fill": None,
        "fill_class": None, "expiry_payout_c": None, "expiry_pnl_c": None,
        "result": None,
    }
    for h in HORIZONS_S:
        row["mid_markout_%gs_c" % h] = None
        row["micro_markout_%gs_c" % h] = None
        row["mid_ref_%gs_c" % h] = None
        row["micro_ref_%gs_c" % h] = None

    # --- queue: verified prints at yes-equiv price <= limit advance us, plus
    # phi-attributed unexplained level-size decreases (phi=0 -> q_eff == q0) ---
    vol = 0.0
    q_eff = q0
    reductions = _level_decrease_reductions(
        events, idx, limit, t_enter, trades, phi)
    ri = 0
    fill_ts = None
    for ts, price, size in trades:
        if exp is not None and ts >= exp:
            break  # our resting order settles at expiry; later prints are not ours
        if ts < t_enter:
            continue  # before we even joined the queue (ack latency)
        while ri < len(reductions) and reductions[ri][0] <= ts:
            q_eff = max(q_eff - reductions[ri][1], 0.0)
            ri += 1
        if price > limit:
            continue  # above our limit: does not touch our queue
        vol += size
        if vol > q_eff + order_size:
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


QUEUE_BUCKETS = ((0, 0, "empty"), (1, 10, "1-10"), (11, 50, "11-50"),
                 (51, None, "over50"))
TIME_BUCKETS = ((0, 10, "under10s"), (10, 60, "10-60s"),
                (60, 600, "1-10min"), (600, None, "over10min"))


def _bucket(value, buckets):
    if value is None:
        return None
    for lo, hi, name in buckets:
        if value >= lo and (hi is None or value <= hi):
            return name
    return None


def calibration_table(rows):
    """Fill rate and outcome by queue-ahead and by time-in-book.

    Source: 21coreai's Polymarket fill model, calibrated on live fills
    (https://www.21coreai.com/fill-model, read 2026-12-05), reports its fit in
    exactly these two dimensions and holds 8/8 groups within 20% of the venue;
    an aggregate total can match while the groups underneath are wrong. The
    fill ratio versus a venue is NOT computable here yet (no live maker fills),
    so what is reported is our fill rate, win rate and mean hold-to-expiry P&L
    per bucket - the quantities the operator's loser/winner asymmetry bar
    needs, per bucket rather than in aggregate.
    """
    out = {"by_queue_ahead": {}, "by_time_in_book": {}}
    for name in [b[2] for b in QUEUE_BUCKETS]:
        sel = [r for r in rows
               if _bucket(r.get("queue_ahead"), QUEUE_BUCKETS) == name]
        if not sel:
            continue
        filled = [r for r in sel if r.get("filled")]
        pnls = [r["expiry_pnl_c"] for r in filled
                if r.get("expiry_pnl_c") is not None]
        out["by_queue_ahead"][name] = {
            "n": len(sel),
            "fills": len(filled),
            "fill_rate": round(len(filled) / len(sel), 4),
            "mean_pnl_c": (round(sum(pnls) / len(pnls), 4)
                           if pnls else None),
            "pnl_n": len(pnls),
        }
    for name in [b[2] for b in TIME_BUCKETS]:
        sel = []
        for r in rows:
            if not r.get("filled") or r.get("fill_ts_ms") is None:
                continue
            joined = r.get("entry_ts_ms")
            if joined is None:
                continue
            joined += r.get("ack_ms") or 0.0
            secs = (r["fill_ts_ms"] - joined) / 1000.0
            if _bucket(secs, TIME_BUCKETS) == name:
                sel.append(r)
        if not sel:
            continue
        pnls = [r["expiry_pnl_c"] for r in sel
                if r.get("expiry_pnl_c") is not None]
        wins = [r for r in sel if r.get("result") == "yes"]
        out["by_time_in_book"][name] = {
            "n": len(sel),
            "win_rate": round(len(wins) / len(sel), 4),
            "mean_pnl_c": (round(sum(pnls) / len(pnls), 4)
                           if pnls else None),
            "pnl_n": len(pnls),
        }
    return out


def fill_asymmetry(rows):
    """fill|WINNER vs fill|LOSER on entries with a known outcome.

    The operator's measured bar: a fill model that fills 98-100% of everything
    is a price-touch model, and a real one must show losers filling more
    readily than winners (measured live: fill|LOSER 0.96-1.00 vs fill|WINNER
    0.84). Returns None when either side has no known outcome.
    """
    won = [r for r in rows if r.get("result") == "yes"]
    lost = [r for r in rows if r.get("result") == "no"]
    if not won or not lost:
        return None

    def rate(sel):
        return sum(1 for r in sel if r.get("filled")) / len(sel)

    return {
        "n_win": len(won), "n_lose": len(lost),
        "fill_rate_winner": round(rate(won), 4),
        "fill_rate_loser": round(rate(lost), 4),
        "asymmetry": round(rate(lost) - rate(won), 4),
    }


def run(book_paths, trade_paths, band=DEFAULT_BAND, tte_min=DEFAULT_TTE_MIN,
        order_size=DEFAULT_ORDER_SIZE, ack_ms=None, fetch_results=True,
        api_sleep=0.1, verbose=False, phi=0.0):
    """Simulate one honest resting entry per ticker with recorded depth.

    phi is the cancel-allocation knob (see attribute_book_decrease); the default
    0.0 is the conservative edge. Report the bracket [phi=0, phi=1], never a
    point estimate.
    """
    phi = min(max(float(phi), 0.0), 1.0)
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
                             order_size=order_size, ack_ms=ack_ms, fetch=fetch,
                             phi=phi)
        if fetch and row["filled"]:
            time.sleep(api_sleep)  # sequential ~0.1s between result lookups
        rows.append(row)
        if row["filled"]:
            fills += 1
    summary = {
        "markets_scanned": len(books),
        "entries_simulated": entries,
        "fills": fills,
        "phi": phi,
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
        "calibration": calibration_table(rows),
        "fill_asymmetry": fill_asymmetry(rows),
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
    p.add_argument("--phi", type=float, default=0.0,
                   help="cancel-allocation knob in [0,1] (default 0.0: "
                        "unexplained level-size decreases never advance us)")
    p.add_argument("--json", default=None, help="write rows/summary JSON here")
    a = p.parse_args(argv)
    lo, hi = (float(x) for x in a.band.replace(" ", "").split("-"))
    rows, summary = run(a.book or [DEFAULT_BOOK], a.trades or [DEFAULT_TRADES],
                        band=(lo, hi), tte_min=a.tte_min,
                        order_size=a.order_size, ack_ms=a.ack_ms,
                        fetch_results=not a.no_network, phi=a.phi)
    print(json.dumps(summary, indent=2, sort_keys=True))
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"summary": summary, "rows": rows}, f, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
