"""
markout_recorder.py — Post-fill markout / inventory recording (dry-only, gated).

Records fills with book mid at fill time, tracks book mids per market per cycle,
and computes post-fill markouts at configured time offsets (T+0/1s/5s/30s).
Per-market/side inventory is tracked. Depth tiers [0,1,2,3-5,>5] and latency
tier T1 are recorded per fill. All output is JSONL to config.MARKOUT_LOG_FILE.

Markout convention (signed in the maker's direction, positive = adverse):
  Buy (yes):  markout = target_mid - fill_price
  Sell (no):  markout = fill_price - target_mid

No-op when MAKER_DEPTH_ENABLED is False.
"""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import config

_LOG: list[dict] = []
_LOG_LOCK = threading.Lock()
_WRITTEN = 0  # index of entries already flushed to JSONL

# Per-market book mid history: {market_id: [(iso_ts, mid_prob), ...]}
_book_mids: dict[str, list[tuple[str, float]]] = defaultdict(list)
_book_mids_lock = threading.Lock()

# Per-market/side inventory: {(market_id, side): net_size}
_inventory: dict[tuple[str, str], float] = defaultdict(float)
_inventory_lock = threading.Lock()

_DEPTH_TIERS = [t.strip() for t in str(getattr(config, "MAKER_DEPTH_DEPTH_TIERS", "0,1,2,3-5,>5")).split(",")]
_MARKOUT_OFFSETS_S = [float(o.strip()) for o in str(getattr(config, "MAKER_DEPTH_MARKOUT_OFFSETS_S", "0,1,5,30")).split(",") if o.strip()]
_LATENCY_TIER = str(getattr(config, "MAKER_DEPTH_LATENCY_TIER", "T1"))
_LOG_FILE = Path(getattr(config, "MARKOUT_LOG_FILE", None) or "")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _depth_tier(depth_ticks: Optional[int]) -> str:
    """Bucket a depth tick count into configured tiers."""
    if depth_ticks is None:
        return "unknown"
    try:
        d = int(depth_ticks)
    except (TypeError, ValueError):
        return "unknown"
    for tier in _DEPTH_TIERS:
        tier = tier.strip()
        if tier.startswith(">"):
            try:
                if d > int(tier[1:]):
                    return tier
            except ValueError:
                continue
        elif "-" in tier:
            try:
                lo, hi = tier.split("-", 1)
                if int(lo) <= d <= int(hi):
                    return tier
            except ValueError:
                continue
        else:
            try:
                if d == int(tier):
                    return tier
            except ValueError:
                continue
    return ">5" if d > 5 else "unknown"


def _markout_for(side: str, fill_price: float, target_mid: Optional[float]) -> Optional[float]:
    """Signed post-fill markout in probability units.

    Positive = adverse move against the maker (market moved against the fill).
    """
    if target_mid is None:
        return None
    s = (side or "").lower()
    if s == "yes":
        return round(target_mid - fill_price, 6)
    if s == "no":
        return round(fill_price - target_mid, 6)
    return None


def _lookup_mid_at_or_after(market_id: str, fill_ts: str, offset_s: float) -> Optional[float]:
    """Find the first book mid at or after fill_ts + offset_s for a market."""
    try:
        fill_dt = datetime.fromisoformat(fill_ts)
    except (TypeError, ValueError):
        return None
    target_dt = fill_dt + timedelta(seconds=offset_s)
    with _book_mids_lock:
        history = list(_book_mids.get(market_id, []))
    for ts, mid in history:
        try:
            rec_dt = datetime.fromisoformat(ts)
        except (TypeError, ValueError):
            continue
        if rec_dt >= target_dt:
            return mid
    return None


def record_fill(market_id="", side="", size=0.0, fill_price=0.0,
                book_mid_at_fill=None, order_id="", depth_ticks=None):
    """Record a fill for markout analysis.

    Captures the fill with book mid at fill time, depth tier, latency tier,
    and per-market/side inventory update. T+0 markout is computed immediately
    if book_mid_at_fill is known; later offsets are computed in tick() as
    future book mids arrive.
    """
    if not getattr(config, "MAKER_DEPTH_ENABLED", False):
        return None

    entry = {
        "ts": _now_iso(),
        "type": "fill",
        "market_id": market_id,
        "side": side,
        "size": float(size),
        "fill_price": float(fill_price),
        "book_mid_at_fill": book_mid_at_fill,
        "order_id": order_id,
        "depth_ticks": depth_ticks,
        "depth_tier": _depth_tier(depth_ticks),
        "latency_tier": _LATENCY_TIER,
    }

    # T+0 markout computable immediately if book_mid_at_fill is known
    if book_mid_at_fill is not None:
        m0 = _markout_for(side, float(fill_price), float(book_mid_at_fill))
        if m0 is not None:
            entry["markout_T+0s"] = m0

    with _LOG_LOCK:
        _LOG.append(entry)

    # Update per-market/side inventory
    with _inventory_lock:
        s = (side or "").lower()
        sign = 1.0 if s == "yes" else -1.0 if s == "no" else 0.0
        _inventory[(market_id, side)] += sign * float(size)

    return entry


def tick(book_mid_by_market=None):
    """Record the cycle's book mids and compute pending markouts.

    book_mid_by_market: {market_id: mid_probability} for this cycle.
    For each pending fill, computes markouts at each configured offset
    when a book mid is available at (fill_ts + offset).
    """
    if not getattr(config, "MAKER_DEPTH_ENABLED", False):
        return None

    book_mid_by_market = book_mid_by_market or {}
    now = _now_iso()

    with _book_mids_lock:
        for market_id, mid in book_mid_by_market.items():
            if mid is not None:
                _book_mids[market_id].append((now, float(mid)))
                if len(_book_mids[market_id]) > 1000:
                    _book_mids[market_id] = _book_mids[market_id][-1000:]

    # Compute markouts for fills at each offset not yet computed
    newly_computed: list[dict] = []
    with _LOG_LOCK:
        for entry in _LOG:
            if entry.get("type") != "fill":
                continue
            fill_price = entry["fill_price"]
            side = entry["side"]
            market_id = entry["market_id"]
            fill_ts = entry["ts"]
            for offset_s in _MARKOUT_OFFSETS_S:
                key = f"markout_T+{offset_s:g}s"
                if key in entry:
                    continue  # already computed
                target = _lookup_mid_at_or_after(market_id, fill_ts, offset_s)
                if target is not None:
                    entry[key] = _markout_for(side, fill_price, target)
                    newly_computed.append(entry)

    _flush()
    return newly_computed


def cycle_summary():
    """Return the cycle summary dict with markout stats and inventory."""
    if not getattr(config, "MAKER_DEPTH_ENABLED", False):
        return {"maker_depth": {"enabled": False}}

    with _LOG_LOCK:
        fills = [e for e in _LOG if e.get("type") == "fill"]
    with _inventory_lock:
        inv = dict(_inventory)

    # Aggregate markouts per horizon
    per_horizon = {}
    for offset_s in _MARKOUT_OFFSETS_S:
        key = f"markout_T+{offset_s:g}s"
        values = [e[key] for e in fills if key in e and e[key] is not None]
        per_horizon[key] = {
            "computable": len(values),
            "total": len(fills),
            "mean_adverse_cents": round(sum(values) / len(values) * 100, 4) if values else None,
        }

    return {
        "maker_depth": {
            "enabled": True,
            "fills": len(fills),
            "inventory": {f"{m}|{s}": round(v, 4) for (m, s), v in inv.items()},
            "markouts": per_horizon,
            "depth_tiers": _DEPTH_TIERS,
            "latency_tier": _LATENCY_TIER,
        }
    }


def _flush():
    """Append not-yet-written log entries to the JSONL markout log file."""
    global _WRITTEN
    if not _LOG_FILE:
        return
    with _LOG_LOCK:
        pending = _LOG[_WRITTEN:]
        _WRITTEN = len(_LOG)
    if not pending:
        return
    try:
        _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_LOG_FILE, "a") as f:
            for entry in pending:
                f.write(json.dumps(entry) + "\n")
    except Exception:
        pass