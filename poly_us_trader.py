"""
poly_us_trader.py — Polymarket US Paper Trading Engine ($100 Starting Bankroll).

Monitors Polymarket US production API (api.polymarket.us), scans active markets across
crypto and event categories, evaluates high-probability favorite pricing (92c-99c),
validates order parameters with real orders.preview calls, simulates paper fills,
and tracks portfolio mark-to-market equity and venue settlements.

Usage:
    python poly_us_trader.py --once
    python poly_us_trader.py --interval 15
    python poly_us_trader.py --status
"""

import argparse
import fcntl
import json
import logging
import logging.handlers
import math
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

def _load_bs_calibration():
    """Lazy import of scripts/bs_calibration.

    B16: the sys.path mutation and the import run on first use, not at module
    import time — importing poly_us_trader must stay side-effect free.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
    from bs_calibration import RollingCalibrationMonitor, AdaptiveVolatilityScaler
    return RollingCalibrationMonitor, AdaptiveVolatilityScaler


import polymarket_us_client
import poly_us_stream  # L4: WebSocket price stream, REST fallback
import markout_recorder  # np4: post-fill markout/inventory recording (dry-only, gated)
import resting_guard  # L5: resting-order protection
import risk
import latency  # L1: latency recorder
import crossvenue
import crossvenue_edge
import sizing  # T15-40: sizing policy across venues
import box_arbitrage  # T15-30: cross-venue box arbitrage detection
from expiry_core import get_expiry_min_prob, get_polymarket_us_taker_coeff, polymarket_us_taker_fee, evaluate_expiry_candidate, polymarket_us_promo_active  # R6: dynamic confidence, taker coeff, fee, promo, telemetry
import config
import report_state  # B19 operator visibility hook
from resilience import systemd_notify
from local_db import get_local_db, get_shared_exposure_db
from local_db import PolyLocalDB, get_poly_db  # D2: poly local DB + legacy importer
from emit import emit_event  # N3: local durable outbox

# Optional ML fair-value model (torch may not be installed everywhere).
try:
    from ml_model import MLFairValue
except Exception:  # torch or ml_model unavailable -> ML gate disabled
    MLFairValue = None

# One anchor for every runtime path: SUPERBOT_DATA_DIR (repo-local local_data/
# by default). Launching from any CWD writes the same files (R13).
DATA_DIR = config.SUPERBOT_DATA_DIR / "poly_us"
STATE_FILE = DATA_DIR / "poly_us_state.json"
LEDGER_FILE = DATA_DIR / "poly_us_paper_ledger.jsonl"
POLY_US_LOG_FILE = DATA_DIR / "poly_us_dry.log"
# S-34: how many pruned-ladder slugs per cycle are pushed to the stream in
# priority (soonest-expiry) order. The venue allows 10 subscription requests
# per connection and each request carries ~50 symbols per channel, so the
# practical ladder ceiling per connection is ~200-250 symbols; anything above
# it waits for the scheduled churn reconnect and uses the REST fallback.
POLY_LADDER_TRACK_CAP = int(os.environ.get("POLY_LADDER_TRACK_CAP", "200") or 200)
# S-48: the firm-wide WS ingress budget is ~24 symbols at ~4 msg/s per symbol
# (Lane BD's 100 msg/s firm cap, and the recorder's MAX_SLUGS=25 already sits
# on that line). The trader's tracked set is capped to that share: own slugs
# first (a held market must never wait on REST), then the ladder's soonest
# closing rows. Everything above the cap keeps its REST fallback in
# _bbo_for_slug - never unpriced, only un-streamed.
POLY_STREAM_SYMBOL_BUDGET = int(os.environ.get("POLY_STREAM_SYMBOL_BUDGET", "24") or 24)
POLY_STREAM_ENABLED = bool(os.environ.get("POLY_STREAM_ENABLED", False))
LOCK_FILE = config.SUPERBOT_DATA_DIR / ".lock_poly"
CALIBRATION_FILE = DATA_DIR / "bs_calibration_ledger.jsonl"  # D2 legacy importer

# ── M2: MemPalace parity through the M1 bridge ────────────────────────
# Operational-only checkpoint fields — never narrative text. The local DB
# is the record; MemPalace carries hints and durable notes only.
_MP_CHECKPOINT_EVERY = int(os.environ.get("MEMPALACE_CHECKPOINT_INTERVAL", 5))
_MP_REPO_ROOT = Path(__file__).resolve().parent
_MP_GIT_COMMIT = ""
_MP_CONFIG_HASH = ""

# B6: harvest-first slug routing. Only slugs from a harvest the venue actually
# LISTED belong here, so an errored or empty harvest leaves the set empty and
# the skip below stays off. shortcut: one union across assets, so an asset whose
# harvest errored while another listed has its real slugs skipped for that cycle;
# upgrade by harvesting and filtering per asset at the enumeration site.
_real_slugs: set = set()


# -- Orch-RM reward-aware rerank (shadow layer only) -----------------------
# Re-orders gate-passed opportunities by calibrated reward score without
# touching gates, admission, sizing, risk, or trade count. Fail-open: if the
# feature flag is off, weights are missing/stale/invalid, or the orch_rm
# module cannot be imported, the existing base sort order is preserved.
# # reviewed: default enabled so the rerank is active once Omicron lands the
# config keys; getattr defaults keep it working before then.
def _orch_rm_rerank_opportunities(opps, base_sort_key):
    """Return opps reordered by Orch-RM reward score, fail-open.

    Primary: reward score descending. Tie-break: existing base_sort_key
    (expiry soonest first). Never drops, adds, or modifies opps.
    """
    if not getattr(config, "ORCH_RM_RERANK_ENABLED", True):
        return sorted(opps, key=base_sort_key)
    if len(opps) < 2:
        return sorted(opps, key=base_sort_key)
    try:
        from scripts import orch_rm as _orm  # namespace package import
        weights = _orm.load_reward_weights(
            path=getattr(config, "ORCH_RM_WEIGHTS_PATH",
                           "/var/lib/hydrogenbot/orch_rm_weights.json"),
            max_age_seconds=getattr(config, "ORCH_RM_WEIGHTS_MAX_AGE_SECONDS",
                                    3600.0),
        )
    except Exception:
        # weights unavailable -> fail open, keep base order
        return sorted(opps, key=base_sort_key)
    if not weights:
        return sorted(opps, key=base_sort_key)

    def _features(opp):
        price = opp.get("price")
        try:
            price_f = float(price)
        except (TypeError, ValueError):
            price_f = 0.0
        # opp price is 0..1 dollars; convert to cents. If already > 1.0 treat
        # as cents (defensive for alternate quote units).
        entry_price_cents = int(round(price_f * 100)) if price_f <= 1.0 else int(round(price_f))
        try:
            claimed_edge_cents = float(opp.get("cross_edge_cents") or 0.0)
        except (TypeError, ValueError):
            claimed_edge_cents = 0.0
        hours_left = opp.get("hours_left")
        if hours_left is not None:
            try:
                minutes_left = float(hours_left) * 60.0
            except (TypeError, ValueError):
                minutes_left = 0.0
        else:
            end_date = opp.get("end_date") or ""
            try:
                dt = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
                minutes_left = max(0.0, (dt.timestamp() - time.time()) / 60.0)
            except Exception:
                minutes_left = 0.0
        return {
            "entry_price_cents": entry_price_cents,
            "claimed_edge_cents": claimed_edge_cents,
            "minutes_left": minutes_left,
        }

    scored = []
    for opp in opps:
        try:
            features = _features(opp)
            score = _orm.score_trade_features(features, weights)
        except Exception:
            # per-opp scoring failure -> fail open, sort last preserving base order
            score = float("-inf")
        scored.append((score, opp))

    # Score descending (negate for ascending sort), tie-break by base key.
    scored.sort(key=lambda item: (-item[0], base_sort_key(item[1])))
    reranked = [opp for _, opp in scored]

    base_order = [o.get("slug", "") for o in sorted(opps, key=base_sort_key)]
    new_order = [o.get("slug", "") for o in reranked]
    if base_order != new_order:
        log.info("ORCH_RM POLY RERANK order changed: %s -> %s",
                 " > ".join(base_order), " > ".join(new_order))
    return reranked


def _mp_git_commit() -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=2,
                           cwd=str(_MP_REPO_ROOT))
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _mp_config_hash() -> str:
    # Canonical hash, so Kalshi and Polymarket are checked against the same
    # dry-validated reference rather than two different definitions.
    try:
        return config.config_hash()
    except Exception:
        return ""


_MP_GIT_COMMIT = _mp_git_commit()
_MP_CONFIG_HASH = _mp_config_hash()


def _mp_bridge():
    """The shared M1 bridge, started on first use. Returns None (never
    raises) when MemPalace is unavailable — parity features degrade off."""
    global _mp_bridge_inst
    if _mp_bridge_inst is not None:
        return _mp_bridge_inst
    try:
        saved_path = list(sys.path)  # mempalace.logstream mutates sys.path
        import agent_identity
        import mempalace_bridge
        sys.path = saved_path
        _mp_bridge_inst = mempalace_bridge.get_default_bridge(agent_identity.POLY_TRADER)
        _mp_bridge_inst.start()
        return _mp_bridge_inst
    except Exception as e:
        log.warning("MemPalace bridge unavailable (%s) - parity features disabled", type(e).__name__)
        return None


_mp_bridge_inst = None


def _mp_resume_hint() -> Optional[dict]:
    """Last checkpoint from this venue as a resume hint (startup-only read).
    The local DB wins on any conflict; the hint never overrides state.
    T13-42: read goes through the bridge (single sanctioned access path),
    never a direct Logstream open."""
    try:
        import agent_identity
        import mempalace_bridge
        events = mempalace_bridge.get_default_bridge(
            agent_identity.POLY_TRADER).read_events(
            topic="agent-agent-checkpoint",
            from_agent=agent_identity.POLY_TRADER,
            order="desc", limit=10)
        for ev in events or []:
            body = ev.get("body") or ""
            idx = body.find("data={")
            if idx < 0:
                continue
            data_str = body[idx + 5:]  # Include the opening brace
            # Find the end of the JSON object by matching braces
            brace_count = 0
            end_idx = -1
            for i, c in enumerate(data_str):
                if c == '{':
                    brace_count += 1
                elif c == '}':
                    brace_count -= 1
                    if brace_count == 0:
                        end_idx = i + 1
                        break
            if end_idx <= 0:
                continue
            json_str = data_str[:end_idx]
            try:
                data = json.loads(json_str)
            except ValueError:
                continue
            if data.get("venue") == "poly":
                return data
        return None
    except Exception:
        return None

# B19: operator-visibility reporter, created lazily inside cycle().
_poly_state_reporter = None

log = logging.getLogger("poly_us_trader")

# A8: market list pagination. The API pages with limit/offset; a short page is
# the end of the list. A full page at the cap means the scan is truncated and
# must be announced rather than silently losing markets.
_SCAN_PAGE_SIZE = 100
_SCAN_MAX_PAGES = 10

# A8: per-cycle request cap for scan_markets. The venue publishes a 20 req/s
# per-IP public ceiling; this cap keeps a single cycle's counted requests
# (discovery lists + event scan) within budget so coincident refreshes never
# exceed 40 counted requests.
_POLY_SCAN_REQUEST_CAP = 40

# == Alpha 429 remedy (b): TTL on the two /v1/markets list calls ==
# Measured on the 60-min AFTER journal (66 cycles): the crypto list and the
# general list in scan_markets are 1,321 of 3,962 venue GETs = 22.0/min =
# 33% of all traffic (20 calls per cycle). The same journal's events path
# (search_events/get_event_by_slug) is 11.9/min and carries the near-expiry
# rows, so it is deliberately NOT throttled. On the real 1,500-row tree NO
# row expires within 240 min and 100% of admitted opportunities are day
# markets at 702-738 min (11.7-12.3h) left, so 300s ages the tree by
# 0.68-0.71% of the remaining life of any row it can still admit; a row that
# does expire inside the TTL is still surfaced by the events path below.
_DISCOVERY_TTL_SECONDS = float(getattr(config, "POLY_DISCOVERY_TTL_SECONDS", 300))
_discovery_lists_cache: dict = {}
_discovery_lists_lock = threading.Lock()


# A8: TTL cache for event-scan results so the updown-15m + per-symbol
# event searches (search_events + get_event_by_slug) are not repeated on
# every 15s cycle. Without this, scan_markets burns 50+ venue requests
# per cycle even when no market state changed, blowing the 40-request
# per-cycle budget. Event data is relatively stable within a minute.
_EVENT_SCAN_TTL_SECONDS = float(getattr(config, "POLY_EVENT_SCAN_TTL_SECONDS", 60))
_event_scan_cache: dict = {}
_event_scan_lock = threading.Lock()


def _discovery_lists_get() -> Optional[dict]:
    """Merged crypto+general list tree, or None when absent or older than the TTL."""
    with _discovery_lists_lock:
        hit = _discovery_lists_cache.get("tree")
        if hit is None:
            return None
        stored_at, tree = hit
        if (time.monotonic() - stored_at) > _DISCOVERY_TTL_SECONDS:
            _discovery_lists_cache.pop("tree", None)
            return None
        return tree


def _discovery_lists_put(tree: dict) -> None:
    with _discovery_lists_lock:
        _discovery_lists_cache["tree"] = (time.monotonic(), tree)


def _event_scan_get() -> Optional[dict]:
    """Cached event-scan results, or None when absent or older than the TTL."""
    with _event_scan_lock:
        hit = _event_scan_cache.get("tree")
        if hit is None:
            return None
        stored_at, tree = hit
        if (time.monotonic() - stored_at) > _EVENT_SCAN_TTL_SECONDS:
            _event_scan_cache.pop("tree", None)
            return None
        return tree


def _event_scan_put(tree: dict) -> None:
    with _event_scan_lock:
        _event_scan_cache["tree"] = (time.monotonic(), tree)


# A9: run-path lock retries (systemd restart races); --reset uses a single try.
_LOCK_ATTEMPTS = 5

# R17: SIGTERM/SIGINT set this flag; the main loop exits cleanly after the
# current cycle instead of dying mid-write (state/ledger stay consistent).
_stop_requested = False


def _request_stop(signum, frame):
    global _stop_requested
    _stop_requested = True


def _sleep_with_watchdog(seconds: float, chunk: float = 30.0) -> None:
    """Sleep in chunks, pinging the systemd watchdog after each one (A10).

    The engine only pings after a successful cycle, so a long backoff sleep
    (up to 300s) would let WatchdogSec=120 kill the service mid-backoff and
    turn a calm backoff into a restart loop. Ping at least every `chunk`
    seconds (30s < 60s acceptance bound, well under WatchdogSec).
    """
    remaining = float(seconds)
    while remaining > 0:
        time.sleep(min(chunk, remaining))
        remaining -= chunk
        systemd_notify("WATCHDOG=1")



def _daily_crypto_slug_excluded(slug) -> bool:
    """S-32: the daily above/below crypto slugs are dead weight in the scan.

    MEASURED, not assumed: they are 87.4-90.1% of the unit's /v1/markets/<slug>/bbo
    attempts (Lane AA's 40m01s live window: 1,035 of 1,184; Lane AC's independent
    68-minute re-measure: 1,866 of 2,071) and 51.6% of all venue GETs, their books are
    unreadable or 429'd, and they produced zero candidates - so they consume the shared
    20 req/s per-IP budget for nothing. The match is narrow on the measured grammar so
    the 15m and hourly updown markets cannot match; tests/test_poly_daily_slug_filter.py
    pins the keep/drop sets against real slugs.
    """
    if not slug:
        return False
    return "-above-day-" in slug or "-below-day-" in slug


def market_end_dt(market: dict):
    """Single source of truth for a market's end time (R5).

    ``assetPriceTerms.windowEnd`` (event-window markets) wins over ``endDate``.
    ``gameStartTime`` is a game's START, never an end, so it is deliberately
    not consulted. Returns None when no parseable end time exists.
    """
    terms = market.get("assetPriceTerms") or {}
    for candidate in (terms.get("windowEnd"), market.get("endDate")):
        if not candidate:
            continue
        try:
            dt = datetime.fromisoformat(str(candidate).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
    return None


def _amount_float(amount: dict | None) -> Optional[float]:
    """Parse Polymarket US amount object: {'value': '0.0100', 'currency': 'USD'} -> float."""
    if not amount or "value" not in amount:
        return None
    try:
        return float(amount["value"])
    except (TypeError, ValueError):
        return None


def _book_yes_prices(book: dict):
    """(yes_bid, yes_ask) from a Polymarket US BBO response; (None, None) if unreadable.

    Handles both legacy format (bbo.yes_bid/yes_ask) and current API format:
    {'marketData': {'bestBid': {'value': '...', 'currency': 'USD'}, 'bestAsk': {...}}}
    """
    if not isinstance(book, dict):
        return None, None
    
    # Current API format: marketData.bestBid / bestAsk
    market_data = book.get("marketData")
    if isinstance(market_data, dict):
        bid = _amount_float(market_data.get("bestBid"))
        ask = _amount_float(market_data.get("bestAsk"))
        if bid is not None or ask is not None:
            return bid, ask
    
    # Legacy format: bbo.yes_bid / yes_ask
    bbo = book.get("bbo") if isinstance(book.get("bbo"), dict) else book
    try:
        bid = float(bbo["yes_bid"])
        ask = float(bbo["yes_ask"])
        return bid, ask
    except (KeyError, TypeError, ValueError):
        return None, None


# == Alpha 429 remedy (a): per-slug BBO TTL cache in front of the REST
# fallback. ====================================================
# Measured on the 60-min AFTER journal (66 cycles): 58.5% of all bbo polls
# (1,010/1,727) are intra-cycle same-slug repeats (25.8 polls/cycle over 10.7
# slugs) and 64.1% of the 551 recorded 429s are those repeats, so the cache
# deletes repeat traffic without touching the scan. The measured re-poll gaps
# are p10=1.0s p50=9.0s p90=38.0s: a 5.0s TTL removes 286 of the 1,010
# repeats (16.6% of all bbo polls, 39 of the 551 429s).
# The cache key is the slug: the venue's /bbo response carries the whole book
# (yes bid/ask, from which the NO side is derived), so a (slug, side) key
# would hold two copies of one response.
# Quote-age bound: at adj_sigma 0.80 annualised, a 5.0s move is
# 0.80*sqrt(5.0/31,536,000) = 3.2e-4 = 0.032% of price (0.030c at 95c),
# sub-tick on the cent grid for the admitted day-market band at 702-738 min
# (11.7-12.3h) to expiry, whose own remaining vol is 8.5e-3. Only a 200 with
# a readable quote populates the cache: a 429 or an unreadable book leaves
# the entry absent, so the next call retries the venue instead of inheriting
# a failure for the TTL. An entry older than the TTL is dropped on read, so
# the cache never serves a stale quote into a fill path. The WS stream (L4/
# S-7) is preferred above and bypasses the cache entirely; this cache only
# serves while the stream is down.
_BBO_TTL_SECONDS = float(getattr(config, "POLY_BBO_TTL_SECONDS", 5.0))
_bbo_ttl_cache: dict = {}
_bbo_ttl_lock = threading.Lock()

# S-21: the bracket path's OWN full-book TTL. The bbo cache above holds only the
# two-sided top, and _depth_at_price sums the ladder BENEATH it, so it cannot use
# that cache - which is exactly why the bracket path re-fetched what the ladder
# path had just fetched. MEASURED (round 47, on the post-S-5 window): 365 of 475 =
# 76.84% of all host 429s came from this duplication, 284 of 976 bracket requests
# were sub-5s duplicates of a ladder 200, and 365 of 365 bracket 429s followed a
# prior 429 on the same slug (429s are never negatively cached by design, so a
# throttled slug was re-requested every cycle). One cache keyed by slug, one TTL,
# both paths read and write it - so the second fetch in a cycle becomes a hit.
# Memory is bounded by the TTL times the slug count: 5.0s over the ~21 slugs the
# unit polls, released on read once older than the TTL.
_book_ttl_cache: dict = {}
_book_ttl_lock = threading.Lock()

# == S-42: one cycle-scoped register of every slug whose book is polled ==
# MEASURED (2026-12-07): the S-5 prune publishes rows_in/with_strike/
# modelable/inside_cushion/pruned/daily_crypto_excluded, but no counter names
# the KEPT rows or the rows actually POLLED, so the polled set could only be
# reconstructed - and the reconstruction that read "197 in-cushion + 111 daily"
# against the 645 kept rows reported 337 polled rows from an unfunnelled path.
# The truth is rows_in == pruned + daily + kept, polled <= kept UNION the own
# branch (positions + resting orders), and no daily slug is ever polled. This
# register is accounting only: it records what the two funnel points below
# already do, and never changes which rows are polled.
_cycle_polled_slugs: set = set()
_cycle_polled_lock = threading.Lock()


def _poll_reset() -> None:
    """Clear the per-cycle polled-slug register (cycle() start)."""
    with _cycle_polled_lock:
        _cycle_polled_slugs.clear()


def _poll_record(slug) -> None:
    """Record one polled slug, whatever served it (stream or REST)."""
    if not slug:
        return
    with _cycle_polled_lock:
        _cycle_polled_slugs.add(str(slug))


def _polled_snapshot() -> set:
    """The distinct slugs polled since the last _poll_reset()."""
    with _cycle_polled_lock:
        return set(_cycle_polled_slugs)


def _book_ttl_get(slug: str) -> Optional[dict]:
    """Cached REST book for a slug, or None when absent or older than the TTL."""
    with _book_ttl_lock:
        hit = _book_ttl_cache.get(slug)
        if hit is None:
            return None
        stored_at, book = hit
        if (time.monotonic() - stored_at) > _BBO_TTL_SECONDS:
            _book_ttl_cache.pop(slug, None)
            return None  # never serve a book older than the TTL
        return book


def _book_ttl_put(slug: str, book: dict) -> None:
    with _book_ttl_lock:
        _book_ttl_cache[slug] = (time.monotonic(), book)


def _market_book(slug: str) -> dict:
    """The venue book for a slug, TTL-cached ONCE for every caller.

    Before S-21 each of the two evaluation paths called
    polymarket_us_client.get_market_book() itself, so one cycle fetched the same
    slug twice - once through the ladder's TTL-cached bbo path and once through
    _depth_at_price's uncached path. A 429 is never cached (by design, so a
    throttled response cannot be mistaken for a book), which means a throttled
    slug was re-requested on every cycle for the whole window. THIS is the single
    fetch point: both paths now share one TTL window per slug.
    """
    _poll_record(slug)  # reviewed: accounting only - the S-42 polled register
    hit = _book_ttl_get(slug)
    if hit is not None:
        return hit
    try:
        book = polymarket_us_client.get_market_book(slug) or {}
    except Exception:
        return {}
    if book:
        # A one-sided book/BBO must not be cached: it would be served for the
        # TTL and block recovery of a complete two-sided maker quote.
        bid, ask = _book_yes_prices(book)
        if bid is not None and ask is not None:  # reviewed: partial REST book is not cacheable for maker entry
            _book_ttl_put(slug, book)
    return book


def _bbo_ttl_get(slug: str) -> Optional[tuple]:
    """Cached REST quote for a slug, or None when absent or older than the TTL."""
    with _bbo_ttl_lock:
        hit = _bbo_ttl_cache.get(slug)
        if hit is None:
            return None
        stored_at, quote = hit
        if (time.monotonic() - stored_at) > _BBO_TTL_SECONDS:
            _bbo_ttl_cache.pop(slug, None)
            return None  # never serve a quote older than the TTL
        return quote


def _bbo_ttl_put(slug: str, quote: tuple) -> None:
    with _bbo_ttl_lock:
        _bbo_ttl_cache[slug] = (time.monotonic(), quote)


def _ladder_stream_priority(ladder: list, own_slugs: list, budget: int) -> tuple:
    """The slugs the market-data stream should track, in priority order (S-46).

    Own slugs first (a held market must never wait on REST), then the pruned
    ladder's soonest-closing rows, capped at `budget` symbols. Ordering uses
    market_end_dt - the single source of truth for a row's end time - because
    the merged /v1/markets payload carries `endDate`, NOT `end_date`: reading
    the snake_case key returned None for every row, the "soonest-expiry" sort
    was a stable no-op, and the cap then took the ladder in scan-insertion
    order (the yearly pricerange rows the ladder never prices) while every
    polled slug fell through to REST (S-46).

    budget: total symbols, own slugs included (S-48: ~24 at ~4 msg/s each is
    the firm-wide ingress budget; the recorder's MAX_SLUGS=25 already sits on
    that line). Rows above the cap are NOT dropped from the ladder: the caller
    keeps evaluating them and _bbo_for_slug prices them over REST. Returns
    (priority, ladder_rows_deferred_to_rest).
    """
    remaining = max(0, int(budget))

    def _end_key(m):
        end_dt = market_end_dt(m)
        return end_dt.timestamp() if end_dt is not None else float("inf")
    # reviewed: slug tie-break so the cap is order-independent under tied
    # end times (S-49: the tracked set depended on scan-insertion order)
    ordered = sorted(ladder, key=lambda m: (_end_key(m), m.get("slug") or ""))
    tracked: list[str] = []
    for m in ordered:
        slug = m.get("slug")
        if not slug or slug in tracked:
            continue
        if len(tracked) >= remaining:
            break
        tracked.append(slug)
    priority = list(dict.fromkeys(list(own_slugs) + tracked))
    return priority, len(ordered) - len(tracked)


def _apply_ladder_stream_subscription(stream, ladder: list, own_slugs: list,
                                      funnel: dict) -> None:
    """Track the pruned ladder on the market-data stream; record the shape.

    S-46: an EMPTY tracked set is the defect, so an empty priority is recorded
    in the funnel as stream_tracked_total=0 and the track_batch call is never
    made with an empty list - the stream cannot then look subscribed while
    serving nothing.
    """
    budget = max(0, POLY_STREAM_SYMBOL_BUDGET - len(set(own_slugs)))
    priority, deferred = _ladder_stream_priority(ladder, own_slugs, budget)
    funnel["stream_tracked_total"] = len(priority)
    funnel["stream_symbol_budget"] = POLY_STREAM_SYMBOL_BUDGET
    funnel["stream_ladder_deferred_rest"] = deferred
    if not priority:
        funnel["stream_tracked_new"] = 0
        return
    funnel["stream_tracked_new"] = stream.track_batch(priority)


def _bbo_for_slug(slug: str) -> tuple[Optional[float], Optional[float]]:
    """Return (yes_bid, yes_ask) for a slug from the WebSocket stream cache,
    falling back to a TTL-cached REST get_market_book() when the stream is
    unavailable or has no data for the slug. L4: streaming price feed with
    REST fallback; Alpha 429 remedy (a): the REST fallback is TTL-cached."""
    stream = poly_us_stream.get_poly_stream()
    # S-73: POLY_STREAM_ENABLED gating — only preference WS when explicitly
    # enabled in DRY mode; fail-closed: when disabled, fall through to exact
    # same REST paths as today (TTL cache + fresh _market_book).
    poly_stream_enabled = bool(os.environ.get("POLY_STREAM_ENABLED", False)) and bool(
        config.DRY_RUN
    )
    # S-42: this is the BBO poll - record the slug whichever branch serves it.
    # The REST fallback is also recorded inside _market_book, which is the
    # point _depth_at_price uses, so the union covers every book poll.
    _poll_record(slug)  # reviewed: accounting only - the S-42 polled register
    # B6: when _real_slugs is populated, skip REST calls for slugs not in the
    # harvested set to avoid 404s and wasted rate-limit budget. The stream
    # cache and TTL cache are still valid paths. Gated on a non-empty
    # set: an empty or errored harvest must fail OPEN to the old path,
    # never silently block every slug - that is the zero-candidate
    # failure class this repo has already been bitten by.
    # NOTE: we do NOT return None here — REST is the only working price source
    # when the stream is not connected, and _market_book already handles 404s
    # gracefully (returns {}). Returning None here blocks ALL access including
    # REST, which is why Poly US books were unreadable after the cushion fix.
    if _real_slugs and slug not in _real_slugs:
        # Skip stream+REST for unharvested slugs to avoid 404s and wasted
        # rate-limit budget. TTL cache is still checked below; if empty, the
        # code falls through to _market_book which handles 404s gracefully.
        pass
    else:
        if stream is not None and stream.is_connected() and poly_stream_enabled:
            bbo = stream.get_bbo(slug)
            # Only a two-sided stream quote is usable for maker entry; a partial
            # (one side None) must fall through to the TTL cache / REST fallback
            # instead of poisoning the maker path with an unquoted book.
            if bbo is not None and (bbo.yes_bid is not None and bbo.yes_ask is not None):  # reviewed: partial stream BBO is not a maker-ready quote
                return bbo.yes_bid, bbo.yes_ask
    hit = _bbo_ttl_get(slug)
    if hit is not None:
        return hit
    # REST fallback (same shape as _book_yes_prices input). S-21: routed through
    # _market_book so the full book is cached ONCE per slug per TTL and the
    # bracket path's _depth_at_price reads the same copy instead of fetching it
    # again. `ok` is now "the book was non-empty", which is the same signal the
    # old try/except carried - an empty book is not cached and not a quote.
    book = _market_book(slug)
    quote = _book_yes_prices(book)
    # Cache only a complete two-sided quote: a partial REST quote must never
    # poison the TTL cache and block the maker path for the TTL window.
    if book and (quote[0] is not None and quote[1] is not None):  # reviewed: partial REST quote is not cacheable for maker entry
        _bbo_ttl_put(slug, quote)
    return quote


def _poly_ws_metrics_log() -> None:
    """Log WS trial metrics for Hermes review (DRY-only, no LIVE impact).

    Silent unless POLY_STREAM_ENABLED is set AND DRY_RUN is true — default OFF
    means exact current behavior (no WS preference, no metrics line).
    """
    if not (bool(os.environ.get("POLY_STREAM_ENABLED", False)) and bool(config.DRY_RUN)):
        return
    stream = poly_us_stream.get_poly_stream()
    if stream is None:
        log.debug("WS metrics: no stream instance available")
        return
    if not stream.is_connected():
        log.debug("WS metrics: stream not connected")
        return
    import time as _time
    now = _time.time()
    # Connection uptime in SECONDS this cycle (report as seconds, not a
    # fraction - the fraction needs the cycle window, which the caller has).
    uptime_seconds = 0.0
    connected_since = float(getattr(stream, "_connected_since", 0.0) or 0.0)
    if connected_since > 0.0:
        uptime_seconds = max(0.0, now - connected_since)
    # Subscription budget spent per connection
    subs = stream.subscription_stats()
    # BBO fetch latency: approximate — WS cache hit vs REST fallback
    # measured per-cycle in the caller; here we just record the connection state
    log.info(
        "WS TRIAL metrics: connected=%s uptime_seconds=%.1f "
        "markets_requests=%d private_requests=%d tracked=%d",
        stream.is_connected(),
        uptime_seconds,
        subs.get("markets_requests", 0),
        subs.get("private_requests", 0),
        subs.get("tracked", 0),
    )

    # 429 rate on REST BBO: will be measured externally via cycle-level tally;
    # this log line is a placeholder for the Hermes-reviewed metric.
    log.info("WS TRIAL 429_rate: placeholder — measured per-cycle in gate validation")

    # Slug coverage: tracked vs polled via REST
    tracked = subs.get("tracked", 0)
    rest_fallback_slugs = max(0, POLY_STREAM_SYMBOL_BUDGET - tracked)
    log.info(
        "WS TRIAL slug_coverage: tracked_by_ws=%d fallback_to_rest=%d "
        "total_budget=%d",
        tracked, rest_fallback_slugs, POLY_STREAM_SYMBOL_BUDGET,
    )


def _bbo_for_slug_cached(slug: str) -> tuple[Optional[float], Optional[float]]:
    """H7: cache-only BBO for the resting guard — never makes a REST call.

    A missing or disconnected stream returns (None, None); the guard then
    reports feed_stale for that slug instead of blocking on the network.
    S-73: the WS path is gated exactly like _bbo_for_slug - only DRY with
    POLY_STREAM_ENABLED set may read the stream; live always returns
    (None, None) here (the guard then uses its non-stream staleness path).
    """
    if bool(os.environ.get("POLY_STREAM_ENABLED", False)) and bool(config.DRY_RUN):
        stream = poly_us_stream.get_poly_stream()
        if stream is not None and stream.is_connected():
            bbo = stream.get_bbo(slug)
            if bbo is not None:
                return bbo.yes_bid, bbo.yes_ask
    return None, None


def _depth_at_price(slug: str, side: str, limit_price: float) -> float:
    """Visible contracts buyable at `limit_price` or better; 0.0 if unknown.

    A missing book must fail closed: execution already refuses entries whose
    depth is zero. Stream depth is preferred, REST book is the fallback, and
    the NO side is the complement of the YES book.
    """
    if not limit_price or limit_price <= 0:
        return 0.0
    side = (side or "yes").lower()
    # S-73: same DRY-only gate as _bbo_for_slug - live never reads stream
    # depth; the REST book path below is the only live depth source.
    ws_enabled = bool(os.environ.get("POLY_STREAM_ENABLED", False)) and bool(
        config.DRY_RUN)
    try:
        stream = poly_us_stream.get_poly_stream()
        ob = (stream.get_orderbook(slug)
              if ws_enabled and stream is not None and stream.is_connected()
              else None)
        if ob is not None:
            age = time.time() - float(ob.updated_at or 0.0)
            if 0.0 <= age <= 2.0:
                if side == "yes":
                    return float(sum(l.size for l in ob.yes_asks
                                     if l.price <= limit_price))
                if ob.no_asks:
                    return float(sum(l.size for l in ob.no_asks
                                     if l.price <= limit_price))
                # The stream leaves no_asks empty: a NO ask is the complement
                # of the YES bid, so mirror it instead of reporting no depth.
                return float(sum(l.size for l in ob.yes_bids
                                 if 1.0 - l.price <= limit_price))
            # Stale stream book can contain cancelled size; use REST instead.
        # S-21: _market_book, not a direct client call - this was the bypass
        # that made the bracket path re-fetch what the ladder had just fetched
        # (76.84% of all host 429s). One TTL window per slug, shared with the
        # path above.
        book = _market_book(slug)
        if side == "yes":
            return float(sum(float(l["size"]) for l in book.get("asks", [])
                             if float(l["price"]) <= limit_price))
        return float(sum(float(l["size"]) for l in book.get("bids", [])
                         if 1.0 - float(l["price"]) <= limit_price))
    except Exception:
        return 0.0


def _slippage_cents() -> float:
    return float(getattr(config, "PM_SLIPPAGE_TICKS", 1)) * 1.0


def _fee_cents(price_dollars: float) -> float:
    """Per-contract taker fee in cents."""
    return _taker_fee(1.0, price_dollars) * 100.0


def _execution_fee_cents(price_dollars: float, poly_taker: bool) -> float:
    return _fee_cents(price_dollars) if poly_taker else 0.0


def _own_side_prob(ref_prob: float, side: str) -> float:
    """P(the side we actually bought wins).

    Model `ref_prob` is the probability of the Up/long outcome; a NO (Down)
    entry wins the other way round. Every edge, sizing and calibration check
    must use this value or a NO longshot looks like a longshot of the wrong
    event (F-04's poly-side twin, found under NO_ONLY).
    """
    return ref_prob if side == "yes" else 1.0 - ref_prob


def _fill_buy_price(displayed: float, ask) -> float | None:
    """Paper fill at the best ask plus slippage ticks.

    Returns None when the book is unreadable — the caller must not trade
    (A2: never fall back to the displayed mark on an unreadable book).
    """
    if ask is None:
        return None
    slippage = _slippage_cents() / 100.0  # cents -> dollars
    return round(ask + slippage, 4)


def _fill_sell_price(displayed: float, bid) -> float | None:
    """Paper fill at the best bid minus slippage ticks.

    Returns None when the book is unreadable.
    """
    if bid is None:
        return None
    slippage = _slippage_cents() / 100.0  # cents -> dollars
    return round(bid - slippage, 4)


def price_for_maker_entry(book: dict, side: str) -> float | None:
    """Maker entry price for a live post-only order.

    For a YES buy: best bid + 1 tick ($0.01), capped at ask - 1 tick — never
    at or through the ask, so the order can never take liquidity.
    For a NO sell: best ask - 1 tick, capped at bid + 1 tick — never at or
    through the bid.

    Returns None when the book is unreadable or no valid maker price exists.
    (A3: live maker entries must always rest below the ask; paper taker fills
    at the ask are a different model.)
    """
    if not isinstance(book, dict):
        return None
    bbo = book.get("bbo") if isinstance(book.get("bbo"), dict) else book
    tick = 0.01
    try:
        bid = float(bbo["yes_bid"])
        ask = float(bbo["yes_ask"])
    except (KeyError, TypeError, ValueError):
        return None
    if bid is None or ask is None or bid >= ask:
        return None
    if side == "yes":
        price = round(bid + tick, 4)
        cap = round(ask - tick, 4)
        return price if price <= cap else None
    else:  # "no"
        # NO sell as maker: offer at NO bid + tick = (1 - YES ask) + tick,
        # capped at NO ask - tick = (1 - YES bid) - tick. Never at or through
        # the NO bid (which would cross the spread and take liquidity).
        price = round(1.0 - ask + tick, 4)
        cap = round(1.0 - bid - tick, 4)
        return price if price <= cap else None


MAKER_TICK = 0.01
# shortcut: the 2-tick minimum is price_for_maker_entry's own rule, restated here
# for attribution only; if that rule changes, change it in both places.
MAKER_MIN_SPREAD_TICKS = 2


def _refusal_float(value):
    """float(value) or None - the same coercion price_for_maker_entry relies on."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def maker_refusal_reason(book: dict, side: str) -> tuple:
    """Attribution for a maker-entry refusal: (class_name, log_detail).

    Read-only twin of price_for_maker_entry's None branches. It is never called
    from that function, so the decision is unchanged: for the same input
    price_for_maker_entry returns the same value it returned before this
    existed. bid/ask are the YES book legs, which is what the rule itself reads.

    Classes:
      unquoted          - bid or ask is None (or not a number): the venue quoted
                          neither leg, so there is no spread to measure. This is
                          the class the venue's own bidDepth=0/askDepth=0 books
                          land in - a successful READ, not a failed one.
      locked_or_crossed - bid >= ask: no maker price can rest between them.
      sub_2tick_spread  - a real spread narrower than MAKER_MIN_SPREAD_TICKS
                          ticks, so bid + 1 tick sits at or through ask - 1 tick.
      valid_maker_price - defensive: the rule would have returned a price, so a
                          refusal logged with this class is a divergence.
    """
    bid_raw = ask_raw = None
    if isinstance(book, dict):
        bbo = book.get("bbo") if isinstance(book.get("bbo"), dict) else book
        if isinstance(bbo, dict):
            bid_raw, ask_raw = bbo.get("yes_bid"), bbo.get("yes_ask")
    bid = _refusal_float(bid_raw)
    ask = _refusal_float(ask_raw)
    if bid is None or ask is None:
        cls, spread = "unquoted", None
    elif bid >= ask:
        cls, spread = "locked_or_crossed", round((ask - bid) / MAKER_TICK, 2)
    elif (ask - bid) < (MAKER_MIN_SPREAD_TICKS * MAKER_TICK) - 1e-9:
        cls, spread = "sub_2tick_spread", round((ask - bid) / MAKER_TICK, 2)
    else:
        cls, spread = "valid_maker_price", round((ask - bid) / MAKER_TICK, 2)
    detail = "bid=%s ask=%s spread_ticks=%s class=%s" % (
        bid_raw if bid is None else round(bid, 4),
        ask_raw if ask is None else round(ask, 4),
        spread, cls)
    return cls, detail


_POLY_KNOWN_ASSETS = {"BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR"}


def _poly_asset(slug: str, symbol: str = "") -> str:
    asset = str(symbol or "").upper() or risk.market_asset(slug)
    return asset if asset in _POLY_KNOWN_ASSETS else ""


def _correlated_db(db) -> bool:
    required = (
        "upsert_venue_snapshot", "record_order_intent",
        "confirm_order_intent", "release_correlated_reservation",
        "reconcile_correlated_reservations",
    )
    return all(callable(getattr(db, name, None)) for name in required)


def _shared_exposure_db():
    return get_shared_exposure_db()


def _snapshot_publish_interval() -> float:
    """Heartbeat cadence for this venue's exposure snapshot (seconds)."""
    return float(getattr(config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", 2.0))


def _snapshot_publish_loop(trader, stop_event, interval: float) -> None:
    """Publish this venue's exposure snapshot every `interval` seconds.

    The cross-venue interlock fails closed unless EVERY shared venue has a row
    <5.0s fresh in the ONE shared DB (local_db._fresh_snapshots), and the peer
    reserves against THIS row. The trading cycle is 15s nominal but 429 backoff
    stretched it to ~13 minutes in production, so a cycle-end publish left the
    peer blind ~99% of the time and every reservation was rejected. The
    snapshot is state-derived (no REST call), so the heartbeat cannot be
    starved by the API budget it does not touch.
    """
    while not stop_event.wait(interval):
        try:
            db = _shared_exposure_db()
            if _correlated_db(db):
                trader._publish_exposure_snapshot(db, "")
        except Exception as e:
            # A failed tick is the next tick's problem: never kill the loop.
            log.debug("Snapshot heartbeat publish failed: %s", type(e).__name__)


def exposure_by_asset(state: dict) -> dict:
    """A5: total equity (cost) currently exposed per asset symbol.

    Sums open position costs plus resting order costs, grouped by symbol.
    Returns {symbol: total_cost_dollars}.
    """
    exposure: dict = {}
    for p in state.get("positions") or []:
        sym = p.get("symbol") or ""
        exposure[sym] = exposure.get(sym, 0.0) + float(p.get("cost", 0.0) or 0.0)
    for o in state.get("resting_orders") or []:
        sym = o.get("symbol") or ""
        exposure[sym] = exposure.get(sym, 0.0) + float(o.get("cost", 0.0) or 0.0)
    return exposure


def exposure_by_direction(state: dict) -> dict:
    """A5: total equity (cost) exposed per direction (yes/no)."""
    exposure = {"yes": 0.0, "no": 0.0}
    for p in state.get("positions") or []:
        exposure[p.get("side", "yes")] = exposure.get(p.get("side", "yes"), 0.0) + float(p.get("cost", 0.0) or 0.0)
    for o in state.get("resting_orders") or []:
        exposure[o.get("side", "yes")] = exposure.get(o.get("side", "yes"), 0.0) + float(o.get("cost", 0.0) or 0.0)
    return exposure


def exposure_by_expiry(state: dict) -> dict:
    """A5: total equity (cost) exposed per expiry window (end_date)."""
    exposure: dict = {}
    for p in state.get("positions") or []:
        key = p.get("end_date") or "unknown"
        exposure[key] = exposure.get(key, 0.0) + float(p.get("cost", 0.0) or 0.0)
    for o in state.get("resting_orders") or []:
        key = o.get("end_date") or "unknown"
        exposure[key] = exposure.get(key, 0.0) + float(o.get("cost", 0.0) or 0.0)
    return exposure


def _round_cents_half_even(dollars: float) -> float:
    """Round dollars to the nearest cent, banker's rounding (half to even).

    The Polymarket US schedule rounds fees to the cent with round-half-to-even,
    so tiny or near-extreme trades can land on $0.00.
    """
    from decimal import Decimal, ROUND_HALF_EVEN
    return float(Decimal(str(dollars)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def _taker_fee(qty: float, price_dollars: float) -> float:
    """Polymarket US taker fee. Single source of truth: expiry_core, which
    models the API schedule (flat theta 0.0695) plus the 70% taker rebate
    while POLYMARKET_US_PROMO_TAKER_REBATE is active (auto-reverts at
    POLYMARKET_US_PROMO_EXPIRES_AT = 2026-12-30T00:00:00Z; post-promo the
    effective coefficient is 0.0695). Makers pay nothing; paper fills at the
    ask are taker fills, so the taker fee is the honest model.
    legacy_rate keeps the old international constant via PM_FEE_RATE.
    """
    model = getattr(config, "PM_FEE_MODEL", "us_tier")
    if model == "legacy_rate":
        rate = float(getattr(config, "PM_FEE_RATE", 0.07))
        return round(qty * rate * price_dollars * (1.0 - price_dollars), 5)
    return polymarket_us_taker_fee(qty, price_dollars, datetime.now(timezone.utc))


class PolyUSPaperTrader:
    def __init__(self, initial_cash: float = 35.0, reset: bool = False, live_mode: bool = False):
        self.state_file = STATE_FILE
        self.ledger_file = LEDGER_FILE
        self.max_open_positions = 25
        self.live_mode = live_mode
        # L6: (slug, side) pairs already previewed this process — the hot
        # path skips the venue preview once validated. Cleared on reset.
        # These must exist before _load_state/reset_state, which save state.
        self._preview_validated: set = set()
        # Per-cycle rejection-class counts (Option A observability): _reject()
        # increments; cycle() emits the INFO summary and clears. Not a gate input.
        self._reject_counts = {}

    # L6: memo of per-slug static facts (terms/strike/symbol/end date).
        self._static_cache: dict = {}
        # L6: bounded outbox for ledger/DB writes, drained by ONE writer
        # thread. The trading thread only enqueues; flush_ledger() joins.
        self._ledger_q: "queue.Queue" = queue.Queue(maxsize=1024)
        self._ledger_thread: Optional[threading.Thread] = None
        self._ledger_lock = threading.Lock()
        self._ledger_count_lock = threading.Lock()
        self._ledger_pending = 0
        self._ledger_dropped = 0
        if reset:
            self.state = self.reset_state(initial_cash)
        else:
            self.state = self._load_state(initial_cash)
        if live_mode:
            self._seed_live_from_venue()
        self.client = polymarket_us_client._get_client()
        log.info(
            "Fee model: %s (source: docs.polymarket.us/fees, API flat theta 0.0695, "
            "70%% taker rebate through 2026-12-31, auto-revert 2026-12-30T00:00Z); "
            "effective Theta=%.5f. Makers pay no fee.",
            getattr(config, "PM_FEE_MODEL", "us_tier"),
            get_polymarket_us_taker_coeff(datetime.now(timezone.utc)),
        )
        self.auth_client = None
        try:
            self.auth_client = polymarket_us_client._get_authenticated_client()
        except Exception as e:
            log.warning("Polymarket US authenticated client not available: %s", type(e).__name__)

        # Wire in gateway health check at startup
        if polymarket_us_client.health_check():
            log.info("Polymarket US gateway health check: OK")
        else:
            log.warning("Polymarket US gateway health check: FAILED or unreachable")

        # Task 2: continuous Brier calibration + adaptive volatility scaling.
        RollingCalibrationMonitor, AdaptiveVolatilityScaler = _load_bs_calibration()
        self.cal_monitor = RollingCalibrationMonitor(
            ledger_path=str(DATA_DIR / "bs_calibration_ledger.jsonl"))
        self.vol_scaler = AdaptiveVolatilityScaler(
            base_sigma=float(getattr(config, "MODEL_VOLATILITY", 0.80)),
            base_min_z=float(getattr(config, "GATES_MIN_CUSHION_Z", 1.80)),
        )
        self.adjusted_sigma = self.vol_scaler.base_sigma
        self.adjusted_min_z = self.vol_scaler.base_min_z
        self.calibration_halted = False
        self.calibration_reason = "not started"
        self.calibration_probing = False

        # Optional ML fair-value model filter (opt-in via ML_MODEL_PATH).
        self.ml_model = None
        ml_path = getattr(config, "ML_MODEL_PATH", "")
        if ml_path and MLFairValue is not None:
            try:
                self.ml_model = MLFairValue.load(ml_path)
                log.info("ML fair-value model loaded from %s", ml_path)
            except Exception as e:
                log.warning("Failed to load ML model from %s: %s", ml_path, type(e).__name__)
        elif ml_path and MLFairValue is None:
            log.warning("ML_MODEL_PATH set but ml_model/torch unavailable; ML gate disabled")

        # A3: paper fill model — refuse to mix models in one state epoch.
        self.paper_fill_model = getattr(config, "PM_PAPER_FILL_MODEL", "maker")
        if self.paper_fill_model not in ("taker", "maker"):
            # Parity: an invalid value must not silently select the taker model.
            log.warning("PM_PAPER_FILL_MODEL=%r is not 'taker' or 'maker'; defaulting to 'maker'",
                        self.paper_fill_model)
            self.paper_fill_model = "maker"
        # If the persisted state already has positions/orders booked under a
        # different model, refuse to mix — the operator must --reset first.
        existing_models = set()
        for p in self.state.get("positions") or []:
            m = p.get("paper_fill_model", "taker")  # legacy positions are taker
            existing_models.add(m)
        for o in self.state.get("resting_orders") or []:
            m = o.get("paper_fill_model", "taker" if o.get("state") != "resting" else "taker")
            existing_models.add(m)
        if existing_models and self.paper_fill_model not in existing_models:
            log.warning("State already mixes fill models %s; refusing to switch to %s — run --reset first",
                        sorted(existing_models), self.paper_fill_model)
            self.paper_fill_model = None  # disable new entries until reset

        # L5: resting-order guard. One shared lock serialises state mutation
        # between the trading cycle and the guard's fast tick. Construction is
        # inert — the guard only runs from the fast loop started in main().
        self._guard_lock = threading.RLock()

        def _guard_spot(symbol: str):
            # H6: guard reads the live WS tick only — no REST fallback (H7).
            # A stale/missing tick returns None so the guard reports feed_stale.
            price, _age = crossvenue_edge.get_spot_with_age(
                symbol,
                max_age_s=float(getattr(config, "POLY_GUARD_SPOT_MAX_AGE_S", 1.5)),
            )
            return price

        self.resting_guard = resting_guard.RestingGuard(
            lock=self._guard_lock,
            list_orders=lambda: self.state.get("resting_orders") or [],
            cancel_one=self._guard_cancel_order,
            spot_for=_guard_spot,
            bbo_for=_bbo_for_slug_cached,
            feed_age=self._guard_feed_age,
            halt_active=self._guard_halt_active,
            tick=float(getattr(config, "PM_TICK_DOLLARS", 0.01)),
            spot_move_fraction=float(getattr(config, "POLY_GUARD_SPOT_MOVE_FRACTION", 0.5)),
            bbo_ticks=int(getattr(config, "POLY_GUARD_BBO_TICKS", 5)),
            feed_stale_seconds=float(getattr(config, "POLY_GUARD_FEED_STALE_SECONDS", 30.0)),
            recorder=latency.default_recorder,
        )

        # J5: Cached control state for pause_entries — refreshed by background
        # thread to keep database reads off the guard tick hot path.
        self._pause_cache = {"paused": False, "version": 0}
        self._pause_cache_lock = threading.Lock()
        self._pause_cache_thread: Optional[threading.Thread] = None
        self._pause_cache_stop = threading.Event()

    def _reject(self, cls, slug):
        """Log the per-bracket rejection at DEBUG and count it for the cycle's
        BRACKET_REJECT_SUMMARY INFO line. Observability only - no gate change."""
        self._reject_counts[cls] = self._reject_counts.get(cls, 0) + 1
        log.debug("BRACKET_REJECT class=%s slug=%s", cls, slug)

    def _seed_live_from_venue(self) -> None:
        """Seed live sizing from venue state, or close entries on any gap."""
        try:
            data = polymarket_us_client.get_account_balances()
            balances = data.get("balances") if isinstance(data, dict) else None
            if not any(row.get("currency") == "USD" for row in balances or []):
                raise ValueError("USD balance unavailable")
            cash = float(polymarket_us_client.usd_cash_balance(data))
            portfolio = polymarket_us_client.get_portfolio_positions() or {}
            rows = portfolio if isinstance(portfolio, list) else portfolio.get("positions", [])
        except Exception as e:
            self.state["cash"] = 0.0
            self.state["positions"] = []
            self.state["venue_recon_halted"] = True
            self._save_state(self.state)
            log.warning("Live venue seed failed; entries closed: %s",
                        type(e).__name__)
            return

        positions = []
        unknown_cost = False
        for row in rows:
            if not isinstance(row, dict):
                unknown_cost = True
                continue
            try:
                qty = float(row.get("qty") or row.get("quantity") or 0.0)
                if qty <= 0:
                    continue
                raw_cost = row.get("cost", row.get("costBasis"))
                raw_price = row.get("price", row.get("avgEntryPrice"))
                if raw_cost is not None:
                    cost = float(raw_cost)
                    price = float(raw_price) if raw_price is not None else 0.0
                elif raw_price is not None:
                    price = float(raw_price)
                    cost = qty * price
                else:
                    cost = 0.0
                    price = 0.0
                    unknown_cost = True
            except (TypeError, ValueError):
                unknown_cost = True
                continue
            positions.append({
                "slug": row.get("marketSlug") or row.get("slug") or "",
                "question": row.get("question", ""),
                "side": str(row.get("side", "yes")).lower(),
                "qty": qty,
                "price": price,
                "cost": cost,
                "order_id": row.get("orderId") or row.get("id"),
                "paper_fill_model": "maker",
            })
        self.state["cash"] = cash
        self.state["positions"] = positions
        self.state["start_balance"] = cash + sum(p["cost"] for p in positions)
        self.state["venue_recon_halted"] = unknown_cost
        self._save_state(self.state)

    def reset_state(self, initial_cash: float = 35.0, reason: str = "manual_reset") -> dict:
        """Manual reset to a fresh bankroll (--reset only; the bot never auto-resets).

        Lifetime stats (lifetime_realized_pnl, peak_equity, max_drawdown,
        ruin_events, trades_count) survive a reset — losing runs are not erased.
        Positions discarded by the reset are booked at the best available mark
        with a "forfeit" ledger event.
        """
        old = getattr(self, "state", None)
        if old is None:
            old = {}
        old_realized = float(old.get("realized_pnl", 0.0) or 0.0)
        old_lifetime = float(old.get("lifetime_realized_pnl", 0.0) or 0.0)
        self._preview_validated.clear()   # L6: new session re-validates orders
        self._static_cache.clear()        # L6: drop memoized market facts
        forfeit_pnl = 0.0
        for pos in old.get("positions", []):
            mark = float(pos.get("current_price") or pos.get("price") or 0.0)
            qty = float(pos.get("qty", 0) or 0)
            payout = round(mark * qty, 4)
            pnl = round(payout - float(pos.get("cost", 0.0) or 0.0), 4)
            forfeit_pnl = round(forfeit_pnl + pnl, 4)
            self._append_ledger({
                "event": "forfeit",
                "slug": pos.get("slug"),
                "side": pos.get("side"),
                "qty": qty,
                "mark": mark,
                "payout": payout,
                "pnl": pnl,
                "reason": reason,
                "cash_after": initial_cash,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        # Preserve and increment epoch_id across resets (auto-reset will increment it).
        epoch_id = int(old.get("epoch_id", 0) or 0) + 1
        state = {
            "start_balance": initial_cash,
            "cash": initial_cash,
            "positions": [],
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "total_pnl": 0.0,
            "trades_count": int(old.get("trades_count", 0) or 0),
            "lifetime_realized_pnl": round(old_lifetime + old_realized + forfeit_pnl, 4),
            "peak_equity": round(max(float(old.get("peak_equity", initial_cash) or initial_cash), initial_cash), 4),
            "epoch_peak_equity": float(initial_cash),
            "max_drawdown": float(old.get("max_drawdown", 0.0) or 0.0),
            "epoch_max_drawdown": 0.0,
            "ruin_events": int(old.get("ruin_events", 0) or 0),
            "ruin_halted": False,
            "milestones_reached": [float(initial_cash)],
            "window_spent": 0.0,
            "cycles": 0,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "epoch_id": epoch_id,
        }
        # A reset starts a new bankroll epoch; pre-epoch P&L is recomputed from
        # the ledger by _reconcile_ledger().
        state.pop("epoch_started_at", None)
        state.pop("pre_epoch_realized_pnl", None)
        self._reconcile_ledger(state)
        self._save_state(state)
        self.state = state
        self._append_ledger({
            "event": "reset",
            "start_balance": initial_cash,
            "cash": initial_cash,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        self.flush_ledger()
        log.info("Reset Polymarket US paper state (bankroll redacted)")
        return state

    def _try_auto_reset(self) -> bool:
        """Attempt auto-reset when ruin halt fires.

        Hard gate: ALL must hold, else the auto-reset MUST NOT fire and we
        log + continue halted.  Gate: DRY_RUN=True AND POLY_CONFIRM_LIVE=False
        AND KALSHI_CONFIRM_LIVE=False AND live_mode=False.

        Returns True if auto-reset was performed, False if halt remains latched.
        """
        # Hard gate — every condition must be True for auto-reset to fire.
        # KALSHI_CONFIRM_LIVE is an env-var-only flag (config.py reads it via
        # os.environ in its live gate); fail-closed without AttributeError.
        kalshi_confirm_live = (
            bool(getattr(config, "KALSHI_CONFIRM_LIVE", False))
            or os.environ.get("KALSHI_CONFIRM_LIVE", "").strip().lower()
            in ("1", "true", "yes", "on"))
        if not (bool(config.DRY_RUN)  # reviewed: S-44 hard gate for auto-reset
                and not bool(config.POLY_CONFIRM_LIVE)
                and not kalshi_confirm_live
                and not bool(self.live_mode)):
            log.critical(
                "AUTO-REFUSE: ruin halt auto-reset disabled in current config "
                "(DRY_RUN=%s, POLY_CONFIRM_LIVE=%s, KALSHI_CONFIRM_LIVE=%s, live_mode=%s); "
                "halt remains latched",
                config.DRY_RUN, config.POLY_CONFIRM_LIVE, kalshi_confirm_live, self.live_mode)
            return False

        # Compute the new epoch_id: increment from current state, or derive as 1 if absent.
        old_epoch_id = int(self.state.get("epoch_id", 0) or 0)
        new_epoch_id = old_epoch_id + 1

        # Snapshot the halted epoch before resetting — per S-44 / R5 spec.
        now_ts = datetime.now(timezone.utc).isoformat()
        trades_count = int(self.state.get("trades_count", 0) or 0)
        realized_pnl = float(self.state.get("realized_pnl", 0.0) or 0.0)
        realized_loss = -realized_pnl
        max_drawdown = float(
            self.state.get("epoch_max_drawdown",
                           self.state.get("max_drawdown", 0.0)) or 0.0)
        halt_reason = "realized_loss" if realized_loss >= max_drawdown else "drawdown"
        epoch_pf = self._epoch_profit_factor()

        self._append_ledger({
            "event": "auto_reset",
            "epoch_id": old_epoch_id,
            "new_epoch_id": new_epoch_id,
            "epoch_started_at": self.state.get("epoch_started_at", ""),
            "epoch_ended_at": now_ts,
            "trades_count": trades_count,
            "realized_net_pnl": round(realized_pnl, 4),
            "pf": epoch_pf,
            "max_drawdown": round(max_drawdown, 4),
            "halt_reason": halt_reason,
            "triggering_loss": round(realized_loss, 4),
            "timestamp": now_ts,
        })

        # Perform the reset — reset_state increments epoch_id from old to new.
        initial_cash = self._validated_reset_cash()
        self.reset_state(initial_cash=initial_cash, reason="auto_reset")

        log.info(
            "AUTO-RESET: ruin halt auto-reset fired - new epoch %d funded at $%.2f, "
            "ruin_halted=False, prior ledger rows preserved",
            new_epoch_id, initial_cash)
        return True

    def _epoch_profit_factor(self):
        """Profit factor of the CURRENT epoch from ledger realized rows.

        Returns gp/gl; 0.00 only when gp==0 and gl>0; None when unavailable
        (no realized rows, or gross loss 0 with wins present - infinite PF is
        not fabricable as a float). Never returns a fabricated 0.0 on an
        epoch that had wins.
        """
        epoch_start = str(self.state.get("epoch_started_at") or "")
        # Normalize ISO timestamps so Z and +00:00 spellings compare correctly.
        def _ts_key(value):
            try:
                return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except ValueError:
                return None

        start_ts = _ts_key(epoch_start)
        gp = 0.0
        gl = 0.0
        try:
            with open(self.ledger_file) as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("event") not in ("settlement", "rotate_exit", "forfeit"):
                        continue
                    if start_ts is not None:
                        rec_ts = _ts_key(rec.get("timestamp"))
                        if rec_ts is not None and rec_ts < start_ts:
                            continue
                    pnl = float(rec.get("pnl") or 0.0)
                    if pnl > 0:
                        gp += pnl
                    elif pnl < 0:
                        gl -= pnl
        except OSError:
            return None
        if gl > 0:
            return round(gp / gl, 4)
        if gp > 0:
            return None  # infinite PF: wins with no losses - not representable
        return None  # no realized rows in this epoch

    def _validated_reset_cash(self) -> float:
        """POLY_DRY_EPOCH_RESET_CASH validated: non-bool, finite, > 0.

        Falls back cleanly to 10000.0 on any invalid value (never raises).
        """
        raw = getattr(config, "POLY_DRY_EPOCH_RESET_CASH", 10000.0)
        if isinstance(raw, bool):
            return 10000.0
        try:
            cash = float(raw)
        except (TypeError, ValueError):
            return 10000.0
        if not math.isfinite(cash) or cash <= 0:
            return 10000.0
        return cash

    def _daily_loss_key(self) -> str:
        """Return today's date key (YYYY-MM-DD) for daily loss tracking."""
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _track_daily_realized(self, pnl: float) -> None:
        """Update daily realized loss and set halt if limit exceeded."""
        today = self._daily_loss_key()
        if self.state.get("daily_loss_date", today) != today:
            # New day — reset the counter before judging this P&L, otherwise a
            # winning first trade of the day leaves yesterday's loss standing
            # and the next loss halts entries early.
            self.state["daily_loss_date"] = today
            self.state["daily_realized_loss"] = 0.0
            self.state["daily_loss_halted"] = False
        if pnl >= 0:
            return
        daily_loss = float(self.state.get("daily_realized_loss", 0.0) or 0.0)
        daily_loss = round(daily_loss + abs(pnl), 4)
        self.state["daily_realized_loss"] = daily_loss
        # T13-03: limit scales with equity — larger of the fixed dollar floor
        # and POLY_DAILY_LOSS_LIMIT_PCT of current equity (cash + position
        # marks), so a $50k bankroll does not halt on the same $5 that a $35
        # bankroll uses. Never loosens below the dollar floor.
        total_mtm = sum(p.get("mtm_value", p.get("cost", 0.0))
                        for p in self.state.get("positions", []))
        equity = round(float(self.state.get("cash", 0.0) or 0.0) + total_mtm, 2)
        limit = max(
            float(getattr(config, "POLY_DAILY_LOSS_LIMIT_DOLLARS", 5.0)),
            float(getattr(config, "POLY_DAILY_LOSS_LIMIT_PCT", 0.05)) * equity,
        )
        if not self.state.get("daily_loss_halted") and daily_loss >= limit:
            self.state["daily_loss_halted"] = True
            log.warning("Daily realized loss limit reached - halting new entries "
                        "(auto-clears next day; amounts redacted)")

    def _daily_loss_halted(self) -> bool:
        """True when today's realized loss already hit the daily limit.

        Also performs the day rollover so the halt clears automatically at the
        next UTC day even if no settlement event fires.
        """
        today = self._daily_loss_key()
        if self.state.get("daily_loss_date", today) != today:
            _prev = self.state.get("daily_loss_date") or today
            try:
                emit_event("poly_us_trader", "daily.summary",
                           {"date_utc": _prev,
                            "daily_realized_loss": float(self.state.get("daily_realized_loss", 0.0) or 0.0)},
                           key=f"daily.summary:{_prev}")
                self._mp_daily_calibration_drawer()
            except Exception:
                pass
            self.state["daily_loss_date"] = today
            self.state["daily_realized_loss"] = 0.0
            self.state["daily_loss_halted"] = False
        return bool(self.state.get("daily_loss_halted", False))

    # ── M2: MemPalace parity (through the M1 bridge) ─────────────────
    def _mp_mode(self) -> str:
        return "live" if self.live_mode else "dry"

    def _mp_equity(self) -> float:
        """Best-known equity: cash plus the last marked unrealized P&L."""
        cash = float(self.state.get("cash", 0.0) or 0.0)
        unreal = float(self.state.get("unrealized_pnl", 0.0) or 0.0)
        return round(cash + unreal, 2)

    def _mp_open_positions(self) -> list:
        return list(self.state.get("positions") or [])

    def _mp_breaker_state(self) -> dict:
        return {"sync": "local_only"}

    def _mp_checkpoint_payload(self) -> dict:
        """Operational-only checkpoint payload. No narrative fields."""
        return {
            "venue": "poly",
            "mode": self._mp_mode(),
            "epoch": int(time.time()),
            "open_positions": len(self._mp_open_positions()),
            "halt": {
                "ruin": bool(self.state.get("ruin_halted")),
                "venue_recon": bool(self.state.get("venue_recon_halted")),
                "daily_loss": bool(self.state.get("daily_loss_halted")),
                "a1_breaker": bool((self.state.get("a1_breaker") or {}).get("halted")),
            },
            "breaker": self._mp_breaker_state(),
            "last_cycle_ts": datetime.now(timezone.utc).isoformat(),
            "cycles_completed": int(self.state.get("cycles", 0) or 0),
            "git_commit": _MP_GIT_COMMIT,
            "config_hash": _MP_CONFIG_HASH,
        }

    def _mp_checkpoint(self, correlation_id: Optional[str] = None) -> None:
        bridge = _mp_bridge()
        if bridge is None:
            return
        bridge.checkpoint(
            self._mp_checkpoint_payload(),
            correlation_id=correlation_id or f"poly-checkpoint-{int(time.time())}")

    def _mp_halt_drawer(self, reason: str) -> None:
        """One durable drawer per risk halt / breaker trip (what, why, state)."""
        bridge = _mp_bridge()
        if bridge is None:
            return
        a1 = self.state.get("a1_breaker") or {}
        ts = datetime.now(timezone.utc).isoformat()
        bridge.drawer(
            "POLY RISK HALT\n"
            f"reason: {reason}\n"
            f"mode: {self._mp_mode()}\n"
            f"open_positions: {len(self._mp_open_positions())}\n"
            f"ruin_halted: {bool(self.state.get('ruin_halted'))}\n"
            f"venue_recon_halted: {bool(self.state.get('venue_recon_halted'))}\n"
            f"daily_loss_halted: {bool(self.state.get('daily_loss_halted'))}\n"
            f"a1_breaker: halted={bool(a1.get('halted'))} probing={bool(a1.get('probing'))} reason={a1.get('reason') or ''}\n"
            f"ts: {ts}\n"
            f"git_commit: {_MP_GIT_COMMIT}\n"
            f"config_hash: {_MP_CONFIG_HASH}",
            metadata={"venue": "poly", "event": "risk_halt",
                      "reason": str(reason), "mode": self._mp_mode(), "ts": ts})

    def _mp_daily_calibration_drawer(self) -> None:
        """One durable drawer per UTC day with the calibration snapshot."""
        bridge = _mp_bridge()
        if bridge is None:
            return
        try:
            snap = self.cal_monitor.snapshot_rolling()
        except Exception:
            return
        band = snap.get("price_band_92_99c") or {}
        ts = datetime.now(timezone.utc).isoformat()
        bridge.drawer(
            "POLY DAILY CALIBRATION\n"
            f"date_utc: {self.state.get('daily_loss_date')}\n"
            f"n_settled: {snap.get('n')}\n"
            f"rolling_brier: {snap.get('rolling_brier')}\n"
            f"ece: {snap.get('ece')}\n"
            f"trailing_10_win_rate: {snap.get('trailing_10_win_rate')}\n"
            f"overall_win_rate: {snap.get('overall_win_rate')}\n"
            f"band_92_99c: n={band.get('n')} observed_wr={band.get('observed_win_rate')} "
            f"mean_p={band.get('mean_predicted_p')} gap_pp={band.get('calibration_gap_pp')}\n"
            f"ts: {ts}",
            metadata={"venue": "poly", "event": "daily_calibration", "ts": ts})

    def _publish_calibration_facts(self, snap: dict) -> None:
        """Measured win rate per price band as KG facts. Single-valued:
        supersede when the value changes, invalidate when the band stops
        being measured (the rule is retired, the fact is not stale-true)."""
        bridge = _mp_bridge()
        if bridge is None:
            return
        band = snap.get("price_band_92_99c")
        prev = self.state.get("_kg_wr_band_92_99c") or ""
        if band and band.get("n") and band.get("observed_win_rate") is not None:
            new = f"{band['observed_win_rate']:.4f}@n={band['n']}"
            if new != prev:
                if prev:
                    bridge.kg_supersede("poly_us_trader",
                                        "measured_win_rate_92_99c", prev, new)
                else:
                    bridge.kg_add("poly_us_trader",
                                  "measured_win_rate_92_99c", new)
                self.state["_kg_wr_band_92_99c"] = new
        elif prev:
            bridge.kg_invalidate("poly_us_trader",
                                 "measured_win_rate_92_99c", prev)
            self.state.pop("_kg_wr_band_92_99c", None)

    def on_mempalace_session_start(self) -> None:
        """Resume hint (advisory only — the local DB wins), then post online."""
        bridge = _mp_bridge()
        if bridge is None:
            return
        hint = _mp_resume_hint()
        if hint:
            log.info("MemPalace resume hint: cycles=%s last_cycle=%s "
                     "(local DB is authoritative on any conflict)",
                     hint.get("cycles_completed"), hint.get("last_cycle_ts"))
        bridge.status("online", {
            "venue": "poly",
            "mode": self._mp_mode(),
            "epoch": int(time.time()),
            "open_positions": len(self._mp_open_positions()),
            "git_commit": _MP_GIT_COMMIT,
            "config_hash": _MP_CONFIG_HASH,
        })

    def on_mempalace_session_end(self) -> None:
        """Final operational checkpoint at shutdown."""
        try:
            self._mp_checkpoint(correlation_id=f"poly-final-{int(time.time())}")
        except Exception as e:
            log.debug("MemPalace final checkpoint failed: %s", type(e).__name__)

    def _sweep_mempalace_tasks(self) -> None:
        """Sweep the MemPalace inbox for task.request events addressed to this
        agent and acknowledge them. Non-blocking; safe to call every cycle."""
        bridge = _mp_bridge()
        if bridge is None:
            return
        try:
            for task in bridge.drain_tasks():
                # Heartbeats/status events are not tasks — never ack them as one.
                if task.get("type") and task.get("type") != "task.request":
                    continue
                log.info(
                    "MEMPALACE TASK id=%s corr=%s from=%s body=%s",
                    task.get("event_id", ""),
                    task.get("correlation_id", ""),
                    task.get("from_agent", ""),
                    (task.get("body") or "")[:200],
                )
                # Acknowledge the task so the delegation loop closes.
                try:
                    bridge.ack_event(task.get("event_id", ""), "task received by poly_us_trader")
                except Exception as e:
                    log.debug("MemPalace task ack failed: %s", type(e).__name__)
        except Exception as e:
            log.debug("MemPalace task sweep failed: %s", type(e).__name__)

    def _ledger_totals(self):
        """(net realized P&L, settlement count) recorded in the paper ledger."""
        total = 0.0
        settled = 0
        try:
            with open(self.ledger_file) as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue  # torn write: skip the line, not the whole file
                    event = rec.get("event")
                    if event in ("settlement", "rotate_exit", "forfeit"):
                        total += float(rec.get("pnl") or 0.0)
                    if event == "settlement":
                        settled += 1
        except OSError:
            return 0.0, 0
        return round(total, 4), settled

    def _reconcile_ledger(self, state: dict) -> None:
        """Record the ledger's view of realized P&L and shout on any divergence.

        The state file is authoritative for cash, but the ledger is the audit
        trail. A gap means a settlement or rotation reached one and not the
        other — a crash between the two writes, or a bankroll reset that dropped
        open positions. That must be visible, never silent.
        """
        ledger_realized, settled_count = self._ledger_totals()
        state["ledger_realized_pnl"] = ledger_realized
        state["ledger_settlements"] = settled_count
        state["settlements_count"] = max(int(state.get("settlements_count", 0) or 0),
                                         settled_count)
        state_realized = float(state.get("realized_pnl", 0.0) or 0.0)
        # Every bankroll baseline starts somewhere. On the first reconciled run
        # for this state file the baseline begins now; whatever the ledger
        # already recorded predates it. Keeping that split means a refilled
        # bankroll (the old auto-reset) can never read as a break-even curve.
        if "epoch_started_at" not in state:
            state["epoch_started_at"] = datetime.now(timezone.utc).isoformat()
            state["pre_epoch_realized_pnl"] = round(ledger_realized - state_realized, 4)
        pre_epoch = float(state.get("pre_epoch_realized_pnl", 0.0) or 0.0)
        # Invariant: pre-epoch P&L + this epoch's realized P&L == the ledger.
        gap = round(state_realized + pre_epoch - ledger_realized, 4)
        state["ledger_realized_gap"] = gap
        if abs(gap) >= 0.005:
            log.warning("Settlement tracking mismatch (%d settled; amounts "
                        "redacted) - run scripts/poly_ledger_audit.py", settled_count)
        else:
            log.info("Settlement tracking reconciled (%d settled; amounts redacted)",
                     settled_count)

    def _load_state(self, initial_cash: float) -> dict:
        fresh = {
            "start_balance": initial_cash,
            "cash": initial_cash,
            "positions": [],
            "realized_pnl": 0.0,
            "trades_count": 0,
            "lifetime_realized_pnl": 0.0,
            "peak_equity": float(initial_cash),
            "max_drawdown": 0.0,
            "ruin_events": 0,
            "ruin_halted": False,
            "milestones_reached": [float(initial_cash)],
            "settlements_count": 0,
            "settled_realized_pnl": 0.0,
            "ledger_realized_pnl": 0.0,
            "cycles": 0,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                if "cash" in data and "positions" in data:
                    # Older state files predate the lifetime stats; default them.
                    for k, v in fresh.items():
                        data.setdefault(k, v)
                    # Normalise stale nulls left by older code paths (e.g. cycles stored as None).
                    if data.get("cycles") is None:
                        data["cycles"] = 0
                    self._reconcile_ledger(data)
                    # Persist the epoch baseline: without this a restart before
                    # the first cycle's save re-baselines the epoch timestamp.
                    self._save_state(data)
                    return data
                raise ValueError("state file missing required keys (cash/positions)")
            except Exception as e:
                log.error("Paper state file %s unreadable (%s) - refusing to reseed",
                          self.state_file, type(e).__name__)
                raise
        self._reconcile_ledger(fresh)
        self._save_state(fresh)
        return fresh

    def _count_maker_refusal(self, cls: str) -> None:
        """Per-class maker-refusal counter, so the book_unreadable share of
        rejections becomes attributable. The legacy "book_unreadable" key keeps
        its exact meaning (every maker refusal, one each); this only SPLITS what
        that key counts, it never re-points it."""
        buckets = self.state.get("maker_refusal_classes")
        if not isinstance(buckets, dict):
            buckets = {}
        buckets[cls] = int(buckets.get(cls, 0) or 0) + 1
        self.state["maker_refusal_classes"] = buckets

    def _save_state(self, state: dict):
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write to prevent file corruption
        tmp_file = self.state_file.with_name(f"{self.state_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp_file.write_text(json.dumps(state, indent=2))
        os.replace(tmp_file, self.state_file)
        # D2: best-effort position snapshot mirror, deferred to the writer
        # thread (L6). JSON stays authoritative; snapshot the list because
        # the writer drains after this call.
        self._enqueue_ledger(("positions", list(state.get("positions") or [])))

    def _append_ledger(self, record: dict):
        """L6: enqueue only — the writer thread owns the disk. The trading
        thread never touches the ledger file."""
        self._enqueue_ledger(("ledger", record))

    def _ledger_has_entry_capacity(self) -> bool:
        """Reserve room for the position snapshot and ledger record of one entry."""
        with self._ledger_count_lock:
            return self._ledger_pending <= self._ledger_q.maxsize - 2

    def _enqueue_ledger(self, op: tuple):
        self._ensure_ledger_thread()
        with self._ledger_count_lock:
            self._ledger_pending += 1
        # Entry backpressure leaves headroom. If another producer wins the race,
        # wait for the writer rather than discard an accepted financial record.
        self._ledger_q.put(op)

    def _ensure_ledger_thread(self):
        with self._ledger_lock:
            if self._ledger_thread is not None and self._ledger_thread.is_alive():
                return
            self._ledger_thread = threading.Thread(
                target=self._ledger_writer, name="ledger-writer", daemon=True)
            self._ledger_thread.start()

    def _ledger_writer(self):
        while True:
            op = self._ledger_q.get()  # daemon; exits with the process
            try:
                if op[0] == "ledger":
                    self._write_ledger_record(op[1])
                elif op[0] == "positions":
                    try:
                        pdb = self._poly_db()
                        if pdb is not None:
                            pdb.replace_positions(op[1])
                    except Exception as e:
                        log.debug("Poly DB position mirror failed: %s", type(e).__name__)
            except Exception as e:
                log.error("Ledger writer failed on %s: %s", op[0], type(e).__name__)
            finally:
                with self._ledger_count_lock:
                    self._ledger_pending -= 1

    def _write_ledger_record(self, record: dict):
        self.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_file, "a") as f:
            f.write(json.dumps(record) + "\n")
        # D2: best-effort mirror into the local poly DB. Trading never depends
        # on this — any failure leaves the JSON ledger as the only record.
        try:
            pdb = self._poly_db()
            if pdb is not None:
                pdb.mirror_ledger(record)
        except Exception as e:
            log.debug("Poly DB ledger mirror failed: %s", type(e).__name__)

    def flush_ledger(self, timeout: float = 10.0) -> bool:
        """Wait until every enqueued ledger/DB write has hit the disk.
        Returns False (with an error log) if the deadline passes first."""
        deadline = time.time() + timeout
        while True:
            with self._ledger_count_lock:
                pending = self._ledger_pending
            if pending <= 0:
                return True
            if time.time() > deadline:
                log.error("flush_ledger: %d writes still pending after %.1fs",
                          pending, timeout)
                return False
            time.sleep(0.005)

    def cancel_all_resting_orders(self, reason: str = "shutdown") -> int:
        """V2: cancel every venue resting order (live mode only).

        A process that dies with maker orders on the book leaves unmanned
        exposure — the L5 guard cannot evaluate them once this process is
        gone, so graceful shutdown is the last safe moment to pull them.
        Paper mode is a no-op (orders exist only in process state). Never
        raises; returns the number cancelled.
        """
        if not getattr(self, "live_mode", False):
            return 0
        cancelled = 0
        try:
            orders = polymarket_us_client.get_open_orders()
        except Exception as e:
            log.warning("Shutdown cancel: could not list open orders: %s", type(e).__name__)
            return 0
        for o in orders or []:
            oid = o.get("id")
            slug = o.get("marketSlug") or o.get("slug") or ""
            if not oid:
                continue
            try:
                if polymarket_us_client.cancel_order(oid, slug):
                    cancelled += 1
                    log.info("Shutdown cancel: %s on %s cancelled (%s)", oid, slug, reason)
                    emit_event("poly_us_trader", "order.cancelled",
                               {"order_id": oid, "slug": slug, "reason": reason},
                               key=f"order.cancelled:{oid}")
                else:
                    log.warning("Shutdown cancel: venue refused %s", oid)
            except Exception as e:
                log.warning("Shutdown cancel failed for %s: %s", oid, type(e).__name__)
        return cancelled

    def _poly_db(self):
        """D2: the mode-isolated poly LocalDB, or None when unavailable.

        Anchored on the ledger file's directory so tests that redirect
        STATE_FILE/LEDGER_FILE into a tmp dir get their own DB, while
        production (ledger under local_data/poly_us/) lands the DB in
        local_data/ next to the kalshi one.
        """
        cached = getattr(self, "_poly_db_cache", None)
        if cached is not None:
            return cached
        try:
            parent = Path(self.ledger_file).resolve().parent
            base = parent.parent if parent.name == "poly_us" else parent
            mode = "live" if getattr(self, "live_mode", False) else "dry"
            self._poly_db_cache = PolyLocalDB(
                db_path=str(base / f"superbot_local_poly_{mode}.db"),
                mode=mode, auto_sync=True)
            return self._poly_db_cache
        except Exception as e:
            log.warning("Poly local DB unavailable (JSON ledger still authoritative): %s", type(e).__name__)
            return None

    def _publish_exposure_snapshot(self, db, asset: str) -> bool:
        if not _correlated_db(db):
            return False
        try:
            exposures = {}
            # list() copies: the heartbeat thread publishes from state while
            # cycle() may replace/mutate it - iteration over a live list raises.
            for position in list(self.state.get("positions") or []):
                key = position.get("symbol") or _poly_asset(position.get("slug", ""))
                if key:
                    exposures[key] = exposures.get(key, 0.0) + float(
                        position.get("mtm_value", position.get("cost", 0.0)) or 0.0)
            if self.live_mode:
                mode = "live"
                pending = db.reconcile_correlated_reservations(mode)
                if pending is None:
                    return False
                pending_ids = {
                    p.get("order_id") for p in pending
                    if p.get("venue") == "polymarket_us"
                    and p.get("mode") == mode
                }
                for order in list(self.state.get("resting_orders") or []):
                    if (order.get("state") != "resting"
                            or order.get("client_order_id") in pending_ids):
                        continue
                    key = order.get("symbol") or _poly_asset(order.get("slug", ""))
                    if key:
                        exposures[key] = exposures.get(key, 0.0) + float(
                            order.get("cost", 0.0) or 0.0)
            # Zero-fill every configured asset for the same reason as the
            # Kalshi publisher: absent means zero exposure, not missing data.
            for series in getattr(config, "TARGET_SERIES", []) or []:
                configured = _poly_asset(series)
                if configured:
                    exposures.setdefault(configured, 0.0)
            if asset:
                exposures.setdefault(asset, 0.0)
            return db.upsert_venue_snapshot(
                venue="polymarket_us",
                mode="live" if self.live_mode else "dry",
                cash=float(self.state.get("cash", 0.0) or 0.0),
                exposure=sum(exposures.values()),
                exposures=exposures,
                source_ts=time.time(),
            ) != "failed"
        except Exception as e:
            log.warning("Poly exposure snapshot failed: %s", type(e).__name__)
            return False

    def _release_reservation(self, order: dict, status: str) -> None:
        intent_id = order.get("client_order_id")
        if not intent_id:
            return
        db = _shared_exposure_db()
        if _correlated_db(db):
            db.release_correlated_reservation(
                intent_id, venue_status=status)

    def _on_order_update(self, order: dict) -> None:
        """J2: Callback from Polymarket US stream when an order state changes.
        
        Updates the local order cache so reconcile_live_orders can use stream data
        instead of REST polling. Called from the stream's background thread.
        """
        # The stream's get_order() already caches with freshness; this callback
        # is primarily for logging/debugging. The reconcile reads from the stream
        # cache directly via stream.get_order().
        log.debug("J2: Order update received: id=%s state=%s slug=%s",
                  order.get("order_id"), order.get("state"), order.get("market_slug"))

    def _held_position_qty(self, slug: str):
        """Held contract qty for a slug, or None when the venue cannot answer.

        None is distinct from 0.0 on purpose: reconcile treats "not held" as
        "order cancelled", so a venue failure must not look like zero held or
        a live order's reserved cash is released while the position exists.
        Rows with no recognisable slug are skipped — they are not evidence
        about this market.
        """
        try:
            res = polymarket_us_client.get_portfolio_positions() or {}
        except Exception as e:
            log.warning("Live reconcile: get_portfolio_positions failed: %s", type(e).__name__)
            return None
        rows = []
        if isinstance(res, list):
            rows = res
        elif isinstance(res, dict):
            for k in ("positions", "data", "results"):
                v = res.get(k)
                if isinstance(v, list):
                    rows = v
                    break
        total = 0.0
        for r in rows:
            if not isinstance(r, dict):
                continue
            r_slug = r.get("marketSlug") or r.get("slug") or r.get("market")
            if not r_slug:
                continue  # row without a slug says nothing about this market
            if r_slug != slug:
                continue
            try:
                total += float(r.get("qty") or r.get("quantity") or 0)
            except (TypeError, ValueError):
                pass
        return total

    def reconcile_live_orders(self) -> bool:
        """R3: reconcile live resting orders against venue fills.

        - Order gone from the open list and no longer held -> cancelled, release
          the reserved cash back into available cash.
        - Order gone and still held -> fill confirmed (partial): book the filled
          quantity's position and release the reservation for the unfilled part.
        - Open order older than POLY_RESTING_ORDER_TTL_SECONDS -> cancel and
          release the reservation.

        J2: Uses Polymarket US private WebSocket stream (poly_us_stream) for
        order state instead of REST polling. Falls back to REST if stream unavailable.
        """
        if not self.live_mode:
            return False

        # Try to get order state from the private stream first
        stream = None
        try:
            import poly_us_stream as _pus
            stream = _pus.get_poly_stream()
        except Exception:
            pass

        now = datetime.now(timezone.utc)
        ttl_seconds = float(getattr(config, "POLY_RESTING_ORDER_TTL_SECONDS", 900))

        # A3: per-order fill attribution — subtract quantities already booked
        # for each slug so a never-filled order isn't booked as filled just
        # because an earlier order on the same slug was filled.
        booked_by_slug: dict = {}
        for p in self.state.get("positions") or []:
            bs = p.get("slug")
            if bs:
                booked_by_slug[bs] = booked_by_slug.get(bs, 0) + float(p.get("qty", 0) or 0)

        for o in list(self.state.get("resting_orders") or []):
            if o.get("state") != "resting":
                continue
            oid = o.get("order_id")
            if not oid:
                continue
            placed = datetime.fromisoformat(o.get("placed_at") or now.isoformat())

            # J2: Check order state from stream cache (with freshness)
            stream_order = None
            if stream is not None and stream.is_connected():
                stream_order = stream.get_order(oid)
                if stream_order is not None:
                    age = stream_order.get("age_seconds", 0)
                    # Only use stream data if it's fresh (< 30s)
                    if age < 30.0:
                        state = stream_order.get("state", "")
                        # Still resting and not stale
                        if (state in ("ORDER_STATE_OPEN", "ORDER_STATE_PENDING_NEW", "")
                                and o.get("window_ts") == self.state.get("current_window_ts")
                                and (now - placed).total_seconds() < ttl_seconds):
                            continue  # still resting, same window, not stale
                        # Order filled or cancelled/expired
                        if state in ("ORDER_STATE_FILLED", "ORDER_STATE_CANCELLED", "ORDER_STATE_EXPIRED"):
                            # Use held position to determine if it was a fill
                            held = self._held_position_qty(o.get("slug", ""))
                            if held is None:
                                continue  # venue didn't answer — leave the order resting, retry next cycle
                            slug_held = max(0.0, held - booked_by_slug.get(o.get("slug", ""), 0.0))
                            filled_qty = int(min(float(o.get("qty", 0) or 0), slug_held)) if slug_held > 0 else 0
                            with self._guard_lock:
                                if o.get("state") != "resting":
                                    continue
                                self._resolve_order(o, oid, filled_qty)
                            if filled_qty > 0:
                                _slug = o.get("slug", "")
                                booked_by_slug[_slug] = booked_by_slug.get(_slug, 0.0) + filled_qty
                            continue

            # Fallback to REST polling if stream unavailable or data stale
            try:
                open_orders = polymarket_us_client.get_open_orders() or []
            except Exception as e:
                log.warning("Live reconcile: get_open_orders failed: %s", type(e).__name__)
                return False
            open_ids = {o.get("id") for o in open_orders if o.get("id")}

            if (oid in open_ids and o.get("window_ts") == self.state.get("current_window_ts")
                    and (now - placed).total_seconds() < ttl_seconds):
                continue  # still resting, same window, not stale
            if oid in open_ids:
                cancelled = polymarket_us_client.cancel_order(oid, o.get("slug", ""))
                if cancelled:
                    held = self._held_position_qty(o.get("slug", ""))
                    if held is None:
                        continue  # venue didn't answer — leave order for retry next cycle
                    slug_held = max(0.0, held - booked_by_slug.get(o.get("slug", ""), 0.0))
                    filled_qty = int(min(float(o.get("qty", 0) or 0), slug_held)) if slug_held > 0 else 0
                    if filled_qty > 0:
                        with self._guard_lock:
                            if o.get("state") != "resting":
                                continue
                            self._resolve_order(o, oid, filled_qty)
                        _slug = o.get("slug", "")
                        booked_by_slug[_slug] = booked_by_slug.get(_slug, 0.0) + filled_qty
                        log.info("Live order %s filled partially (%d) before TTL cancel on %s",
                                 oid, filled_qty, _slug)
                        continue
                    with self._guard_lock:
                        if o.get("state") != "resting":
                            continue
                        o["state"] = "cancelled"
                        self._release_reservation(o, "cancelled_ttl")
                        release_cost = float(o.get("cost", 0.0) or 0.0)
                        self.state["cash"] = round(self.state["cash"] + release_cost, 4)
                        self.state["window_spent"] = max(0.0, round(float(self.state.get("window_spent", 0.0) or 0.0) - release_cost, 4))
                    log.info("Live order %s cancelled (TTL) on %s — reserved cash released", oid, o.get("slug", ""))
                    emit_event("poly_us_trader", "order.cancelled",
                               {"order_id": oid, "slug": o.get("slug", ""),
                                "reason": "stale_ttl"},
                               key=f"order.cancelled:{oid}")
                continue
            # Order resolved: filled (if still held) or cancelled by venue/expiry.
            held = self._held_position_qty(o.get("slug", ""))
            if held is None:
                continue  # venue didn't answer — leave the order resting, retry next cycle
            slug_held = max(0.0, held - booked_by_slug.get(o.get("slug", ""), 0.0))
            filled_qty = int(min(float(o.get("qty", 0) or 0), slug_held)) if slug_held > 0 else 0
            with self._guard_lock:
                if o.get("state") != "resting":
                    continue
                self._resolve_order(o, oid, filled_qty)
            if filled_qty > 0:
                _slug = o.get("slug", "")
                booked_by_slug[_slug] = booked_by_slug.get(_slug, 0.0) + filled_qty

        self.state["resting_orders"] = [o for o in self.state.get("resting_orders") or [] if o.get("state") == "resting"]
        return True

    def _resolve_order(self, o: dict, oid: str, filled_qty: int) -> None:
        """Resolve a resting order: either fill or cancel, updating state and emitting events."""
        if filled_qty > 0 and not any(p.get("order_id") == oid for p in self.state.get("positions") or []):
            fill_price = float(o.get("price") or 0.0)
            fill_cost = round(filled_qty * fill_price, 4)
            self.state["cash"] = round(self.state["cash"] + (float(o.get("cost", 0.0) or 0.0) - fill_cost), 4)
            self.state["window_spent"] = max(0.0, round(float(self.state.get("window_spent", 0.0) or 0.0) - (float(o.get("cost", 0.0) or 0.0) - fill_cost), 4))
            # A13: count live trades on the venue-confirmed fill, not at placement.
            self.state["trades_count"] = int(self.state.get("trades_count", 0) or 0) + 1
            self.state["positions"].append({
                "slug": o.get("slug", ""),
                "question": o.get("question", ""),
                "side": o.get("side", ""),
                "price": fill_price,
                "fill_price": fill_price,
                "displayed_price": fill_price,
                "fee": float(o.get("fee", 0.0) or 0.0),
                "source": o.get("source", ""),
                "qty": filled_qty,
                "cost": fill_cost,
                "order_id": oid,
                "client_order_id": o.get("client_order_id"),
                "symbol": o.get("symbol", ""),
                "category": o.get("category", ""),
                "event_slug": o.get("event_slug", ""),
                "opened_at": o.get("placed_at"),
            })
            # D2: record the fill in the local poly DB (best-effort).
            try:
                pdb = self._poly_db()
                if pdb is not None:
                    pdb.record_fill({
                        "order_id": oid,
                        "slug": o.get("slug", ""),
                        "side": o.get("side", ""),
                        "action": "buy",
                        "qty": filled_qty,
                        "price": fill_price,
                        "fee": float(o.get("fee", 0.0) or 0.0),
                        "ts": datetime.now(timezone.utc).isoformat(),
                    })
            except Exception as e:
                log.debug("Poly DB fill record failed: %s", type(e).__name__)
            o["state"] = "filled"
            emit_event("poly_us_trader", "order.filled",
                       {"order_id": oid, "slug": o.get("slug", ""),
                        "side": o.get("side", ""), "filled_qty": float(filled_qty),
                        "fill_price": float(o.get("price") or 0.0)},
                       key=f"order.filled:{oid}:{filled_qty}")
            # np4: record fill for maker-depth markout/inventory study (gated).
            try:
                if getattr(config, "MAKER_DEPTH_ENABLED", False):
                    markout_recorder.record_fill(
                        market_id=o.get("slug", ""),
                        side=o.get("side", ""),
                        size=float(filled_qty),
                        fill_price=float(o.get("price") or 0.0),
                        book_mid_at_fill=None,
                        order_id=oid,
                        depth_ticks=None,
                    )
            except Exception as e:
                log.debug("MarkoutRecorder record_fill failed: %s", type(e).__name__)
        else:
            o["state"] = "cancelled"
            self._release_reservation(o, "cancelled")
            release_cost = float(o.get("cost", 0.0) or 0.0)
            self.state["cash"] = round(self.state["cash"] + release_cost, 4)
            self.state["window_spent"] = max(0.0, round(float(self.state.get("window_spent", 0.0) or 0.0) - release_cost, 4))
            log.info("Live order %s resolved with no held position -> cancelled, reserved cash released", oid)
            emit_event("poly_us_trader", "order.cancelled",
                       {"order_id": oid, "slug": o.get("slug", ""),
                        "reason": "unfilled_expiry"},
                       key=f"order.cancelled:{oid}")

    def reconcile_venue_state(self) -> bool:
        """A13: compare internal bookkeeping to the venue (live mode only).

        (a) venue USD cash vs state cash plus any resting-order reservations
            (the venue balance is not reduced until orders fill or release),
            and (b) per-slug position quantities vs the venue's portfolio
            positions. A mismatch beyond POLY_VENUE_RECON_TOLERANCE_DOLLARS /
            half a contract logs a WARNING, halts new entries
            (venue_recon_halted) until a manual --reset, and appends to the
            ledger. Venue API errors are NOT treated as mismatches — they are
            not evidence either way.
        """
        if not self.live_mode:
            return True
        try:
            bal_data = polymarket_us_client.get_account_balances()
            venue_cash = float(polymarket_us_client.usd_cash_balance(bal_data or {}))
            venue_pos = polymarket_us_client.get_portfolio_positions() or {}
        except Exception as e:
            log.warning("Venue reconcile skipped - venue unavailable: %s",
                        type(e).__name__)
            return True

        reserved = sum(float(o.get("cost", 0.0) or 0.0)
                       for o in self.state.get("resting_orders") or []
                       if o.get("state") == "resting")
        expected_cash = round(float(self.state.get("cash", 0.0) or 0.0) + reserved, 4)
        cash_gap = abs(venue_cash - expected_cash)
        tol = float(getattr(config, "POLY_VENUE_RECON_TOLERANCE_DOLLARS", 1.0) or 1.0)

        state_qty: dict = {}
        for p in self.state.get("positions") or []:
            s = p.get("slug")
            if s:
                state_qty[s] = state_qty.get(s, 0.0) + float(p.get("qty", 0) or 0)
        rows = venue_pos if isinstance(venue_pos, list) else (
            venue_pos.get("positions") if isinstance(venue_pos, dict) else []) or []
        venue_qty: dict = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            s = r.get("marketSlug") or r.get("slug") or r.get("market")
            if not s:
                continue
            try:
                q = float(r.get("qty") or r.get("size") or r.get("quantity") or 0)
            except (TypeError, ValueError):
                continue
            venue_qty[s] = venue_qty.get(s, 0.0) + q
        gaps = {s: [round(state_qty.get(s, 0.0), 4), round(venue_qty.get(s, 0.0), 4)]
                 for s in set(state_qty) | set(venue_qty)
                 if abs(state_qty.get(s, 0.0) - venue_qty.get(s, 0.0)) > 0.5}
        if cash_gap <= tol and not gaps:
            log.info("Venue reconcile OK; positions match on %d slug(s)",
                     len(state_qty))
            return True
        self.state["venue_recon_halted"] = True
        self._append_ledger({"event": "venue_recon_halt",
                             "cash_gap": round(cash_gap, 4),
                             "position_gaps": gaps,
                             "timestamp": datetime.now(timezone.utc).isoformat()})
        emit_event("poly_us_trader", "reconcile.mismatch",
                   {"context": "venue_reconcile",
                    "amounts_redacted": True,
                    "details_redacted": True},
                   key=f"reconcile.mismatch:venue:{datetime.now(timezone.utc):%Y-%m-%dT%H}")
        log.warning("VENUE RECONCILE MISMATCH - new entries HALTED until "
                    "manual --reset (amounts redacted)")
        return False

    def reconcile_paper_maker_orders(self, market_map: dict):
        """A3: fill resting paper maker orders when the book trades through.

        For a YES buy resting at price P: fills if the book's best ask <= P
        (the market has traded down to our price or below).
        For a NO sell resting at price P: fills if the book's best bid >= P
        (the market has traded up to our price or above).
        No fee is charged on maker fills. Stale orders past the TTL are
        cancelled and reserved cash released.
        """
        now = datetime.now(timezone.utc)
        ttl_seconds = float(getattr(config, "POLY_RESTING_ORDER_TTL_SECONDS", 900))
        still_resting = []
        for o in list(self.state.get("resting_orders") or []):
            if o.get("paper_fill_model") != "maker" or o.get("state") != "resting":
                still_resting.append(o)
                continue
            slug = o.get("slug", "")
            side = o.get("side", "")
            resting_price = float(o.get("price", 0.0) or 0.0)
            placed = datetime.fromisoformat(o.get("placed_at") or now.isoformat())
            # TTL: cancel stale resting paper orders.
            if (now - placed).total_seconds() > ttl_seconds:
                o["state"] = "cancelled"
                self._release_reservation(o, "cancelled_ttl")
                release_cost = float(o.get("cost", 0.0) or 0.0)
                self.state["cash"] = round(self.state["cash"] + release_cost, 4)
                self.state["window_spent"] = max(
                    0.0, round(float(self.state.get("window_spent", 0.0) or 0.0) - release_cost, 4))
                log.info("Paper maker order %s cancelled (TTL) on %s — reserved cash released",
                         o.get("order_id"), slug)
                emit_event("poly_us_trader", "order.cancelled",
                           {"order_id": o.get("order_id"), "slug": slug,
                            "reason": "stale_ttl"},
                           key=f"order.cancelled:{o.get('order_id')}")
                continue
            m_info = market_map.get(slug)
            if not m_info:
                # No current market data — keep resting.
                still_resting.append(o)
                continue
            # Use the book from market_map if present (e.g. in tests), else
            # fetch a fresh book for this slug to test the trade-through condition.
            book_in_map = m_info.get("book")
            if isinstance(book_in_map, dict) and book_in_map:
                yes_bid, yes_ask = _book_yes_prices(book_in_map)
            else:
                yes_bid, yes_ask = _bbo_for_slug(slug)
            filled = False
            if side == "yes" and yes_ask is not None and yes_ask <= resting_price:
                # Book has traded down to our buy price or below.
                filled = True
            elif side == "no" and yes_bid is not None and (1.0 - yes_bid) <= resting_price:
                # NO price = 1 - YES bid; fill when the NO bid reaches our NO price.
                filled = True
            if filled:
                qty = int(o.get("qty", 0) or 0)
                fill_price = resting_price
                fill_cost = round(qty * fill_price, 4)  # no maker fee
                self.state["cash"] = round(self.state["cash"] + (float(o.get("cost", 0.0) or 0.0) - fill_cost), 4)
                self.state["window_spent"] = max(
                    0.0, round(float(self.state.get("window_spent", 0.0) or 0.0) - (float(o.get("cost", 0.0) or 0.0) - fill_cost), 4))
                self.state["positions"].append({
                    "slug": slug,
                    "question": o.get("question", ""),
                    "side": side,
                    "price": fill_price,
                    "fill_price": fill_price,
                    "displayed_price": fill_price,
                    "fee": 0.0,
                    "source": o.get("source", ""),
                    "qty": qty,
                    "cost": fill_cost,
                    "order_id": o.get("order_id"),
                    "client_order_id": o.get("client_order_id"),
                    "symbol": o.get("symbol", ""),
                    "category": o.get("category", ""),
                    "event_slug": o.get("event_slug", ""),
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "paper_fill_model": "maker",
                })
                # D2: record the fill in the local poly DB (best-effort).
                try:
                    pdb = self._poly_db()
                    if pdb is not None:
                        pdb.record_fill({
                            "order_id": o.get("order_id"),
                            "slug": slug,
                            "side": side,
                            "action": "buy",
                            "qty": qty,
                            "price": fill_price,
                            "fee": 0.0,
                            "ts": datetime.now(timezone.utc).isoformat(),
                        })
                except Exception as e:
                    log.debug("Poly DB fill record failed: %s", type(e).__name__)
                o["state"] = "filled"
                db = _shared_exposure_db()
                if _correlated_db(db) and o.get("client_order_id"):
                    db.confirm_order_intent(
                        o["client_order_id"],
                        venue_order_id=o.get("order_id", ""),
                        venue_status="filled")
                log.info("Paper maker order %s filled on %s @ %.4f — no maker fee",
                         o.get("order_id"), slug, fill_price)
                emit_event("poly_us_trader", "order.filled",
                           {"order_id": o.get("order_id"), "slug": slug,
                            "side": side, "filled_qty": float(qty),
                            "fill_price": float(fill_price)},
                           key=f"order.filled:{o.get('order_id')}:{qty}")
                # np4: record maker fill for markout/inventory study (gated).
                try:
                    if getattr(config, "MAKER_DEPTH_ENABLED", False):
                        yes_bid, yes_ask = _book_yes_prices(book_in_map) if isinstance(book_in_map, dict) and book_in_map else (None, None)
                        book_mid = None
                        if yes_bid is not None and yes_ask is not None:
                            book_mid = round((yes_bid + yes_ask) / 2.0, 4)
                        markout_recorder.record_fill(
                            market_id=slug,
                            side=side,
                            size=float(qty),
                            fill_price=float(fill_price),
                            book_mid_at_fill=book_mid,
                            order_id=o.get("order_id"),
                            depth_ticks=None,
                        )
                except Exception as e:
                    log.debug("MarkoutRecorder record_fill (maker) failed: %s", type(e).__name__)
            else:
                still_resting.append(o)
        self.state["resting_orders"] = still_resting
        self._save_state(self.state)

    def _note_request(self, n: int = 1) -> None:
        """Count one venue request for the per-cycle budget (A8)."""
        self._cycle_requests = int(getattr(self, "_cycle_requests", 0)) + n

    def _paged_market_list(self, query: dict) -> list:
        """List markets with limit/offset pagination until a short page (A8).

        Logs pages and market count; warns when a full page at the page cap
        means the result is truncated. A page error keeps the pages already
        fetched (matching the old per-scan error handling).
        """
        max_pages = _SCAN_MAX_PAGES
        page_size = _SCAN_PAGE_SIZE
        markets: list = []
        pages = 0
        while pages < max_pages:
            q = dict(query)
            q["limit"] = page_size
            q["offset"] = pages * page_size
            self._note_request(1)
            try:
                res = self.client.get("/v1/markets", query=q, authenticated=False)
            except Exception as e:
                log.debug("Market scan page %d failed: %s", pages + 1, type(e).__name__)
                break
            rows = res.get("markets", []) if isinstance(res, dict) else []
            markets.extend(rows)
            pages += 1
            if len(rows) < page_size:
                log.info("market scan: %d page(s), %d market(s) (query=%s)",
                         pages, len(markets), query)
                return markets
        log.warning("market scan truncated: query=%s hit %d full page(s) (%d markets) "
                    "— results may be incomplete", query, pages, len(markets))
        return markets

    def scan_markets(self) -> list:
        """Scan open active markets across crypto and active categories.

        Both list calls paginate with offset until a short page (A8). The
        parent event slug for each market is carried on the payload
        (`eventSlug`) and stored with positions when they are opened.
        """
        budget = _POLY_SCAN_REQUEST_CAP
        if not self.client:
            return []
        markets_by_slug = {}
        # 1+2. Crypto and general /v1/markets lists, TTL-cached as one merged
        # tree (Alpha 429 remedy (b); see _discovery_lists_get). Within the
        # TTL both list calls are skipped and the cached tree is reused; past
        # it both re-fetch. The events path below is never throttled, so a
        # row expiring inside the TTL is still surfaced there.
        cached_tree = _discovery_lists_get()
        if cached_tree is not None:
            markets_by_slug = dict(cached_tree)
        else:
            # 1. Fetch active crypto price markets (paginated)
            for m in self._paged_market_list({"active": "true", "closed": "false",
                                              "categories": "crypto"}):
                slug = m.get("slug")
                if slug:
                    markets_by_slug[slug] = m

            # 2. Fetch general active markets (paginated)
            for m in self._paged_market_list({"active": "true", "closed": "false"}):
                slug = m.get("slug")
                if slug:
                    markets_by_slug[slug] = m
            _discovery_lists_put(markets_by_slug)

        # 3. Fetch active fast-expiring crypto threshold & up/down markets via events
        # Events path is TTL-cached (see _event_scan_get). Within the TTL both the
        # updown-15m search and the per-symbol fallbacks are skipped; past it both
        # re-fetch. Event data is relatively stable within a minute, so a 60s TTL
        # removes ~30-40 venue requests per cycle (A8).
        cached_events = _event_scan_get()
        if cached_events is not None:
            for m in cached_events:
                m_slug = m.get("slug")
                if m_slug:
                    markets_by_slug[m_slug] = m
        else:
            event_markets: list = []
            try:
                if int(getattr(self, "_cycle_requests", 0)) + 1 > budget:
                    raise RuntimeError("budget exhausted before updown search")
                self._note_request(1)
                events = polymarket_us_client.search_events("updown 15m")
                for ev in events:
                    ev_slug = ev.get("slug", "")
                    if "updown-15m" not in ev_slug:
                        continue  # keep only the 15m family; 5m filtered below too
                    # Budget guard: stop detail fetches once we hit 40 counted requests
                    if int(getattr(self, "_cycle_requests", 0)) + 1 > budget:
                        break
                    self._note_request(1)
                    ev_full = polymarket_us_client.get_event_by_slug(ev_slug)
                    for m in ev_full.get("event", {}).get("markets", []):
                        m_slug = m.get("slug")
                        if m_slug and not m.get("closed", False):
                            markets_by_slug[m_slug] = m
                            event_markets.append(m)
            except Exception as e:
                log.debug("Failed updown-15m event search: %s", type(e).__name__)
            for symbol in ("BTC", "ETH", "SOL", "XRP", "GOLD", "SILVER"):
                try:
                    # Budget guard: skip remaining symbol searches if budget exhausted
                    if int(getattr(self, "_cycle_requests", 0)) + 1 > budget:
                        break
                    self._note_request(1)
                    events = polymarket_us_client.search_events(symbol)
                    for ev in events[:4]:  # Top 4 events per symbol (was 8: budget cap to stay <=40 req/cycle)
                        ev_slug = ev.get("slug")
                        if not ev_slug or "updown-5m" in ev_slug or "-5m-" in ev_slug:
                            continue
                        if "updown-15m" in ev_slug:
                            continue  # already covered by the 3b single search
                        # Budget guard: stop detail fetches once we hit 40 counted requests
                        if int(getattr(self, "_cycle_requests", 0)) + 1 > budget:
                            break
                        self._note_request(1)
                        ev_full = polymarket_us_client.get_event_by_slug(ev_slug)
                        for m in ev_full.get("event", {}).get("markets", []):
                            m_slug = m.get("slug")
                            if m_slug and not m.get("closed", False):
                                markets_by_slug[m_slug] = m
                                event_markets.append(m)
                except Exception as e:
                    log.debug("Failed %s event search: %s", symbol, type(e).__name__)
            _event_scan_put(event_markets)

        return list(markets_by_slug.values())

    def preview_order(self, slug: str, side: str, price_dollars: float, qty: int,
                      good_till_time: str | None = None) -> bool:
        """Validate order against Polymarket US production order preview API.

        Calls the live orders.preview endpoint (even in paper mode) so that
        every simulated fill is backed by HTTP 200 validation against
        api.polymarket.us. L6: the hot path skips the venue round-trip for a
        (slug, side) once validated this process — except in shadow mode
        (GATES_SHADOW_MODE), where every order keeps its preview.
        Returns True only on a successful preview.

        Args:
            good_till_time: Optional ISO-8601 UTC timestamp for TIME_IN_FORCE_GOOD_TILL_DATE.
        """
        key = (slug, side, price_dollars, qty, good_till_time)
        if (not self.live_mode
                and not getattr(config, "GATES_SHADOW_MODE", False)
                and key in self._preview_validated):
            return True
        try:
            res = polymarket_us_client.preview_order(slug, side, price_dollars, qty, good_till_time)
            ok = res is not None
        except Exception as e:
            log.warning("Order preview failed for %s %s @ $%.2f: %s",
                        slug, side, price_dollars, type(e).__name__)
            return False
        if ok:
            self._preview_validated.add(key)
        return ok

    def _record_order_sent(self, start: float):
        """L1: mark the order hand-off. `start` is time.monotonic() captured at
        the start of placement/booking; the delta covers venue submit (live)
        or the local book (paper) — never any disk I/O."""
        latency.default_recorder.record(
            "order_sent", (time.monotonic() - start) * 1000.0)

    def check_settlements(self, market_map: dict):
        """Check settlement status for closed paper positions.

        Paper mode only: when a held position's market settles (venue returns a
        settlement price), the position is closed at that price and the payout is
        credited exactly once — win pays 1.0 per contract, loss 0.0. The position
        is removed from state, a "settlement" event is appended to the paper
        ledger (payout, pnl, cash_after), and realized_pnl / total_pnl are
        updated. Missing or malformed settlement prices keep the position open
        for retry next cycle; any live resting order on the settled market is
        cancelled first; credited positions are persisted before the ledger is
        appended so a crash cannot re-credit.
        """
        remaining_positions = []
        now = datetime.now(timezone.utc)
        # Per-slug caches: all positions in a settled market share one outcome,
        # so fetch settlement once and cancel resting orders once per slug.
        settle_cache = {}
        orders_by_slug: dict | None = None  # None = not fetched yet (live mode only)

        def _settlement(slug: str):
            if slug not in settle_cache:
                try:
                    # Pacing comes from the shared B7 token bucket inside
                    # the client, not from a fixed wait.
                    self._note_request(1)
                    settle_cache[slug] = polymarket_us_client.get_market_settlement(slug)
                except Exception as e:
                    log.debug("Error checking settlement for %s: %s", slug, type(e).__name__)
                    settle_cache[slug] = None
            return settle_cache[slug]

        def _cancel_resting_orders(slug: str):
            nonlocal orders_by_slug
            if not self.live_mode:
                return
            if orders_by_slug is None:
                orders_by_slug = {}
                try:
                    for o in polymarket_us_client.get_open_orders():
                        oslug = o.get("marketSlug") or o.get("slug")
                        if oslug:
                            orders_by_slug.setdefault(oslug, []).append(o)
                except Exception as e:
                    log.warning("Could not list open orders for settlement cancel: %s", type(e).__name__)
                    orders_by_slug = {}
            for o in orders_by_slug.pop(slug, []):
                oid = o.get("id")
                if not oid:
                    continue
                try:
                    if polymarket_us_client.cancel_order(oid, slug):
                        log.info("Cancelled resting order %s on settled market %s", oid, slug)
                        emit_event("poly_us_trader", "order.cancelled",
                                   {"order_id": oid, "slug": slug,
                                    "reason": "market_settled"},
                                   key=f"order.cancelled:{oid}")
                    else:
                        log.warning("cancel_order returned False for %s on %s", oid, slug)
                except Exception as e:
                    log.warning("Failed to cancel resting order %s on %s: %s", oid, slug, type(e).__name__)

        for pos in list(self.state.get("positions", [])):
            slug = pos["slug"]
            m_info = market_map.get(slug)

            # Check if market has closed, resolved, or passed its windowEnd/endDate
            is_closed = m_info.get("closed", False) if m_info else False
            end_dt = market_end_dt(m_info) if m_info else None
            if m_info and not is_closed:
                status = str(m_info.get("status") or "").upper()
                if status in ("RESOLVED", "RESOLVING", "CLOSED"):
                    is_closed = True
                elif end_dt and now >= end_dt:
                    is_closed = True

            # Hold only when the market is KNOWN to still be open. A market with
            # no parseable end time is "unknown", not "open": falling through to
            # the settlement lookup is the only way a position like that ever
            # closes, and holding on it strands the position forever.
            if not is_closed and m_info is not None and end_dt is not None:
                remaining_positions.append(pos)
                continue

            settle_res = _settlement(slug)
            settlement = None
            if isinstance(settle_res, dict):
                settlement = settle_res.get("settlement")
            if settlement is None:
                # A8: only count a failure when the market is KNOWN closed or
                # past its end. A market that merely fell out of the (formerly
                # truncated) scan is "unknown", not stranded — incrementing
                # there produced false STRANDED POSITION warnings every cycle.
                pos_end_dt = None
                raw_end = pos.get("end_date")
                if raw_end:
                    try:
                        pos_end_dt = datetime.fromisoformat(str(raw_end).replace("Z", "+00:00"))
                        if pos_end_dt.tzinfo is None:
                            pos_end_dt = pos_end_dt.replace(tzinfo=timezone.utc)
                    except (TypeError, ValueError):
                        pos_end_dt = None
                if is_closed or (pos_end_dt is not None and now >= pos_end_dt):
                    fail_count = int(pos.get("settle_fail_count", 0)) + 1
                    pos["settle_fail_count"] = fail_count
                    if fail_count % 12 == 0:  # once every 12 cycles (~3 min at 15s)
                        log.warning(
                            "STRANDED POSITION %s: settlement not published after %d consecutive checks "
                            "(past windowEnd: %s) — realized_pnl stuck until venue settles",
                            slug, fail_count, bool(pos.get("end_date")))
                else:
                    log.debug("Settlement unknown for %s and market state unknown — holding "
                              "without counting a failure (A8)", slug)
                remaining_positions.append(pos)
                continue
            try:
                settlement = float(settlement)
            except (TypeError, ValueError):
                log.debug("Malformed settlement price for %s: %r — retrying next cycle", slug, settle_res.get("settlement"))
                remaining_positions.append(pos)
                continue

            # Live resting order on a market that just settled: cancel it first.
            _cancel_resting_orders(slug)

            payout_per_contract = settlement if pos["side"] == "yes" else (1.0 - settlement)
            total_payout = round(payout_per_contract * pos["qty"], 4)
            cost = pos["cost"]
            pnl = round(total_payout - cost, 4)

            # Idempotency key unique per position settlement.
            settle_key = f"poly_settle:{slug}:{pos.get('order_id') or pos.get('opened_at') or slug}:{pos.get('qty')}"

            # Post-settlement state — only adopted if the ledger write is new.
            post_state = dict(self.state)
            post_state["cash"] = round(post_state["cash"] + total_payout, 4)
            post_state["realized_pnl"] = round(post_state.get("realized_pnl", 0.0) + pnl, 4)
            post_state["lifetime_realized_pnl"] = round(
                float(post_state.get("lifetime_realized_pnl", 0.0) or 0.0) + pnl, 4)
            pos_unreal = float(pos.get("unrealized_pnl", 0.0) or 0.0)
            post_state["unrealized_pnl"] = round(post_state.get("unrealized_pnl", 0.0) - pos_unreal, 4)
            post_state["total_pnl"] = round(post_state["realized_pnl"] + post_state.get("unrealized_pnl", 0.0), 4)
            post_state["settlements_count"] = int(post_state.get("settlements_count", 0) or 0) + 1
            post_state["settled_realized_pnl"] = round(
                float(post_state.get("settled_realized_pnl", 0.0) or 0.0) + pnl, 4)
            post_state["positions"] = [p for p in post_state.get("positions", []) if p is not pos]

            # D1: atomically apply ledger row + state snapshot in one SQLite transaction.
            db = get_local_db()
            mode = "live" if self.live_mode else "dry"
            applied = db.apply_poly_settlement(
                settle_key, slug, pnl, post_state,
                venue="polymarket_us",
                mode=mode,
            )

            if applied is True:
                # Newly applied — adopt post-settlement state and book daily loss.
                self.state = post_state
                self._track_daily_realized(pnl)
                # Task 2: reconcile settlement for rolling Brier calibration.
                outcome = 1 if settlement >= 0.5 else 0  # 1 = Yes won
                # D2: mirror the settlement into the local poly DB (best-effort).
                try:
                    pdb = self._poly_db()
                    if pdb is not None:
                        pdb.record_settlement(settle_key, slug, pos, pnl,
                                              total_payout, outcome)
                except Exception as e:
                    log.debug("Poly DB settlement mirror failed: %s", type(e).__name__)
                try:
                    self.cal_monitor.reconcile_settlement(slug, outcome)
                except Exception as e:
                    log.warning("Settlement calibration reconcile failed for %s: %s", slug, type(e).__name__)
                self._append_ledger({
                    "event": "settlement",
                    "settle_key": settle_key,
                    "slug": slug,
                    "side": pos["side"],
                    "qty": pos["qty"],
                    "settlement": settlement,
                    "payout": total_payout,
                    "pnl": pnl,
                    "cash_after": self.state["cash"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
                log.info("SETTLED %s %s (amounts redacted)",
                         slug, pos["side"].upper())
                emit_event("poly_us_trader", "position.settled",
                           {"slug": slug, "order_id": pos.get("order_id"),
                            "side": pos["side"], "qty": pos["qty"],
                            "settle_key": settle_key},
                           key=f"position.settled:{settle_key}")
            elif applied is False:
                # Duplicate — already applied in a prior cycle. Recover the
                # committed post-settlement snapshot so a crash between the DB
                # transaction and the JSON save cannot drop cash/PnL credit.
                try:
                    recovered = db.get_bot_state(f"poly_us_state:{mode}")
                except Exception:
                    recovered = None
                if isinstance(recovered, dict) and "cash" in recovered and "positions" in recovered:
                    self.state = recovered
                else:
                    self.state = post_state
                log.info(
                    "SETTLED (dup) %s %s: recovered post-settlement state, PnL not re-credited",
                    slug, pos["side"].upper(),
                )
            else:
                # DB write failed — keep position open for retry next cycle.
                log.warning(
                    "Settlement DB write failed for %s — keeping position open for retry", slug)
                remaining_positions.append(pos)
                continue

            continue

        self.state["positions"] = remaining_positions
        self._save_state(self.state)

    def _slug_static(self, slug: str, market: dict) -> dict:
        """L6: memoize the per-slug static facts (terms, strike, symbol,
        event slug, end date) that were re-derived on every 15s cycle.
        Terms/strike/asset are fixed for a market's window; hours_left is
        always computed fresh from the end time. Process-lifetime bounded."""
        ent = self._static_cache.get(slug)
        if ent is not None:
            return ent
        terms = market.get("assetPriceTerms") or {}
        # A8: the parent event slug comes from the payload, never from parsing
        # the market slug. Stored on the position so cycle() can re-fetch the
        # parent event when the market drops out of the scan.
        # reviewed: the merged /v1/markets row carries the event slug in
        # `slug` (verified against the recorded payload); eventSlug/event
        # are absent, so the old read was a silent '' (S-49 defect)
        event_slug = market.get("eventSlug") or ""
        if not event_slug and isinstance(market.get("event"), dict):
            event_slug = market["event"].get("slug") or ""
        if not event_slug:
            event_slug = market.get("slug") or ""
        if not event_slug and isinstance(market.get("event"), dict):
            event_slug = market["event"].get("slug") or ""
        end_dt = market_end_dt(market)
        strike_dict = terms.get("strike") or terms.get("priceToBeat")
        strike_val = None
        if strike_dict and isinstance(strike_dict, dict):
            try:
                strike_val = float(strike_dict.get("value", 0))
            except Exception:
                pass
        symbol = (terms.get("asset") or {}).get("symbol", "").upper()
        if not symbol:
            slug_lower = slug.lower()
            if "btc" in slug_lower:
                symbol = "BTC"
            elif "eth" in slug_lower:
                symbol = "ETH"
            elif "sol" in slug_lower:
                symbol = "SOL"
            elif "xrp" in slug_lower:
                symbol = "XRP"
            elif "bnb" in slug_lower:
                symbol = "BNB"
            elif "doge" in slug_lower:
                symbol = "DOGE"
            elif "gold" in slug_lower:
                symbol = "GOLD"
            elif "silver" in slug_lower:
                symbol = "SILVER"
            elif "wti" in slug_lower:
                symbol = "WTI"
            elif "natgas" in slug_lower:
                symbol = "NATGAS"
        ent = {"terms": terms, "event_slug": event_slug, "end_dt": end_dt,
               "end_date": end_dt.isoformat() if end_dt else "",
               "strike_val": strike_val, "symbol": symbol}
        if len(self._static_cache) >= 512:
            self._static_cache.pop(next(iter(self._static_cache)))
        self._static_cache[slug] = ent
        return ent

    def _prune_ladder_outside_cushion(self, markets: list) -> tuple:
        """S-5: keep only the rows whose strike is inside the entry-cushion window.

        The whole point is that this costs ZERO venue requests: the strike comes
        from the row's own terms (via the L6 _slug_static memo), spot from
        crossvenue_edge's cache, and the window's clock from the row's own end
        time. Nothing here fetches, so a pruned slug can never reach
        _bbo_for_slug / polymarket_us_client.get_market_book this cycle.

        Rule (config.POLY_MAX_STRIKE_CUSHION_SIGMA): drop the row when the
        strike is more than that many per-window sigmas from the cached spot,
        i.e. |ln(spot/strike)| > cushion * sigma_t where
        sigma_t = adjusted_sigma * sqrt(minutes_left / 525600) - the same
        annualized vol and the same time scaling _passes_entry_gates uses for
        its z-gate. A row is KEPT (never pruned) whenever the model cannot
        score it: no numeric strike, no cached spot for its asset, no end
        date, already expired, or no usable sigma. Unmodelled rows therefore
        keep exactly their current admission.

        Returns (kept_rows, funnel) where funnel carries the named counts the
        S-5 accountability check reads: rows_in from /v1/markets, rows with a
        usable strike, rows with strike + spot + end, rows inside the cushion,
        and rows pruned.
        """
        sigma = float(getattr(self, "adjusted_sigma", 0.0) or 0.0)
        cushion = float(getattr(config, "POLY_MAX_STRIKE_CUSHION_SIGMA", 3.0))
        funnel = {"rows_in": len(markets), "with_strike": 0, "modelable": 0,
                  "inside_cushion": 0, "pruned": 0,
                  "daily_crypto_excluded": 0,
                  "cushion_sigma": cushion, "sigma": sigma,
                  # S-42: the KEPT buckets the accountability check needs.
                  # Without them rows_in cannot be reconciled to the poll-eligible
                  # set, and the only way to reconstruct it was arithmetic that
                  # read the 111 EXCLUDED daily slugs as ADDED to the polled set.
                  "kept_total": 0, "kept_unmodelled": 0,
                  "kept_no_spot": 0, "kept_no_end_date": 0,
                  "kept_expired": 0, "kept_no_sigma": 0,
                  "non_row_dropped": 0}
        if not (sigma > 0.0 and cushion > 0.0):
            funnel["inside_cushion"] = len(markets)
            funnel["kept_unmodelled"] = len(markets)
            funnel["kept_total"] = len(markets)
            return list(markets), funnel
        now = datetime.now(timezone.utc)
        kept: list = []
        for m in markets:
            if not isinstance(m, dict):
                funnel["non_row_dropped"] += 1
                continue
            slug = m.get("slug")
            if not slug:
                funnel["non_row_dropped"] += 1
                continue
            # S-32: the daily above/below crypto slugs are dead weight - 87-90% of the
            # unit's bbo attempts for zero candidates (Lane AA's 40m01s live window and
            # Lane AC's independent 68-minute re-measure). This prune runs BEFORE any
            # fetch, so unlike the evaluate_opportunity call site the exclusion here
            # actually keeps the slug away from _bbo_for_slug / _market_book - verified
            # on the live unit: ebbd632's evaluate_opportunity-only placement left 115
            # daily-above book calls in the first three minutes after restart.
            if _daily_crypto_slug_excluded(slug):
                funnel["daily_crypto_excluded"] += 1
                continue
            static = self._slug_static(slug, m)
            strike_val = static.get("strike_val")
            if not (strike_val and strike_val > 0.0):
                # Unmodelled: the entry gates pass these through by design.
                funnel["kept_unmodelled"] += 1
                funnel["kept_total"] += 1
                kept.append(m)
                continue
            funnel["with_strike"] += 1
            spot = None
            if static.get("symbol"):
                try:
                    spot = crossvenue_edge.get_cached_spot(static["symbol"])
                except Exception:
                    spot = None
            end_dt = static.get("end_dt")
            if not (spot and spot > 0.0) or end_dt is None:
                if not (spot and spot > 0.0):
                    funnel["kept_no_spot"] += 1
                if end_dt is None:
                    funnel["kept_no_end_date"] += 1
                funnel["kept_total"] += 1
                kept.append(m)
                continue
            funnel["modelable"] += 1
            minutes_left = (end_dt - now).total_seconds() / 60.0
            if minutes_left <= 0.0:
                funnel["kept_expired"] += 1
                funnel["kept_total"] += 1
                kept.append(m)
                continue
            sigma_t = sigma * math.sqrt(minutes_left / 525600.0)
            if sigma_t <= 0.0:
                funnel["kept_no_sigma"] += 1
                funnel["kept_total"] += 1
                kept.append(m)
                continue
            if abs(math.log(spot / strike_val)) <= cushion * sigma_t:
                funnel["inside_cushion"] += 1
                funnel["kept_total"] += 1
                kept.append(m)
            else:
                funnel["pruned"] += 1
                log.debug("S-5 prune %s: strike %.4f is %.2f sigma from spot "
                          "%.4f (limit %.2f)", slug, strike_val,
                          abs(math.log(spot / strike_val)) / sigma_t, spot, cushion)
        if funnel["pruned"]:
            log.info("S-5 ladder prune: %d of %d rows outside the %.2f-sigma "
                     "entry cushion (rows_in=%d with_strike=%d modelable=%d "
                     "kept=%d) - their BBO is not polled",
                     funnel["pruned"], funnel["modelable"], cushion,
                     funnel["rows_in"], funnel["with_strike"],
                     funnel["modelable"], len(kept))
        return kept, funnel

    def evaluate_opportunity(self, market: dict) -> dict | None:
        """Find high-probability favourite opportunities (92c-99c) directly from market data."""
        slug = market.get("slug")
        if not slug:
            return None

        # L6: static facts are memoized per slug; hours_left moves every call.
        _static = self._slug_static(slug, market)
        terms = _static["terms"]
        event_slug = _static["event_slug"]
        end_dt = _static["end_dt"]
        end_date = _static["end_date"]
        hours_left = None
        if end_dt:
            hours_left = (end_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0

        # Only trade markets expiring within max_hours_to_expiry (default 24h) and not already expired
        max_h = getattr(self, "max_hours_to_expiry", 24.0)
        if hours_left is not None:
            if hours_left <= 0.0 or hours_left > max_h:
                return None

        # Filter out 5-minute micro-noise contracts (focus on 15m, hourly, and daily markets with strike cushion)
        if "updown-5m" in slug or "-5m-" in slug:
            return None

        # S-32: drop the daily above/below crypto slugs. MEASURED (Lane AA, 40m01s live
        # journal; Lane AC's independent 68-minute re-measure: 1,866 of 2,071 bbo
        # attempts): this class is 87.4-90.1% of the unit's book attempts and 51.6% of
        # all venue GETs, its books come back unreadable or 429'd, and it produced zero
        # candidates. The predicate is deliberately narrow on the measured grammar
        # ("-above-day-"/"-below-day-") so the 15m and hourly updown markets the
        # strategy trades cannot match; tests/test_poly_daily_slug_filter.py pins it.
        if _daily_crypto_slug_excluded(slug):
            return None

        # Strike/spot resolution shared by BOTH entry paths (R6): the gates must
        # not depend on which branch found the candidate.
        strike_val = _static["strike_val"]
        symbol = _static["symbol"]

        spot = crossvenue_edge.get_cached_spot(symbol) if symbol else None

        # 1. Evaluate cross-venue spot price & distributional fair value edge
        # One sigma per decision (A7): the edge model and the z-gate below use
        # the larger of live vol and the adaptive adjusted_sigma.
        cv_edge = crossvenue_edge.evaluate_crossvenue_edge(market, sigma_floor=self.adjusted_sigma)

        # Range buckets (momentum lane np2): interior two-boundary Price Range
        # rows have no scalar strike, so the one-boundary edge path returns None.
        # Dry-only and flag-gated: no live effect while RANGE_PRICER_ENABLED is
        # false and none at all in live_mode until the range A/B is reviewed.
        range_edge = None
        if (getattr(config, "RANGE_PRICER_ENABLED", False)
                and not getattr(self, "live_mode", False)):  # reviewed: range pricer admission is dry-only and flag-gated
            range_edge = crossvenue_edge.evaluate_crossvenue_range_edge(
                market, spot_override=spot, sigma_floor=self.adjusted_sigma)

        # T15-32: Cross-venue fair value comparison using Kalshi's CDF
        # Fetch Kalshi ladder for the matching event and compare Polymarket price
        # against Kalshi's implied distribution (same strike, same expiry).
        kalshi_cdf_edge = None
        try:
            # Build Kalshi event ticker from Polymarket market info.
            # LIVE slug grammar (measured 2026-12-14, 8/8 real slugs):
            #   "<prefix>-<coin>-updown-<N>m-YYYY-MM-DD-HHMMz" where the
            # HHMM is the window START and the coin is the token before
            # "-updown-". The old regex expected "cpc-" + dashless
            # "20261214-1400" and NO-MATCHED 8/8 real slugs - dead code.
            # PROVEN KX event format (live probe, 3/3 EXISTS):
            #   KX{COIN}15M-{YY}{MON}{DD}{HH}{MM} from the window CLOSE
            # (poly endDate = start + N minutes): btc-updown-15m-...-1315z
            # -> KXBTC15M-26DEC141330 EXISTS.
            import re
            import datetime as dt
            pm_slug = market.get("slug", "")
            m15 = re.search(r"([A-Za-z0-9]+)-updown-(\d+)m-(\d{4})-(\d{2})-(\d{2})-(\d{4})z?$", pm_slug)
            if m15:
                asset = m15.group(1).upper()
                window_min = int(m15.group(2))
                y, mo, dd, hhmm = m15.group(3), m15.group(4), m15.group(5), m15.group(6)
                start = dt.datetime(int(y), int(mo), int(dd), int(hhmm[:2]), int(hhmm[2:]),
                                    tzinfo=timezone.utc)
                close = start + dt.timedelta(minutes=window_min)
                kalshi_event = (f"KX{asset}15M-{close.year % 100:02d}"
                                f"{close.strftime('%b').upper()}{close.day:02d}"
                                f"{close.hour:02d}{close.minute:02d}")
                kalshi_ladder = crossvenue.fetch_kalshi_ladder(kalshi_event)
                if kalshi_ladder:
                    kalshi_cdf = crossvenue.to_cdf(kalshi_ladder)
                    if kalshi_cdf:
                        kalshi_cdf_edge = crossvenue_edge.evaluate_crossvenue_edge_cdf(
                            market, kalshi_cdf, spot_override=spot
                        )
        except Exception as e:
            log.debug("Kalshi CDF comparison failed for %s: %s", slug, type(e).__name__)

        # High-EV favorite hurdle: ref_prob >= MODEL_PROB_MIN (0.96) and favorite band (85c-90c).
        # NOTE: Research (ledger entries 242-246) shows Polymarket US 90-99c band LOSES money
        # (-2.56% at 90-97c per PolyTest 17,002 trades), while 80-90c is profitable (+2.7pts).
        # Tier-1 reviewer (ses_d731f7120ffed5FfjZ3kTEpJ1Y) recommends 85-90c max: keep the
        # profitable slice (85-90c), exclude the losing 90-99c tail.
        # Edge must clear modelled costs (fee + slippage + margin) — the raw 0.5c hurdle
        # was below any plausible spread/model error (R5).
        # Prefer Kalshi CDF edge if available, otherwise the one-boundary edge,
        # and only then the two-boundary range edge.
        chosen_edge = kalshi_cdf_edge or cv_edge or range_edge
        side_prob = (_own_side_prob(chosen_edge["ref_prob"], chosen_edge["best_side"])
                     if chosen_edge else 0.0)
        if (chosen_edge
                and 0.85 <= chosen_edge["best_price"] <= 0.90):
            modelled_cost_cents = (_fee_cents(chosen_edge["best_price"]) + _slippage_cents()
                                   + float(getattr(config, "PM_EDGE_MARGIN_CENTS", 0.5)))
            if chosen_edge["best_edge_cents"] >= modelled_cost_cents:
                # The range model supplies its nearer boundary in `strike` for
                # the shared cushion gate; the raw terms' scalar strike is None
                # for a bucket.
                gate_strike = chosen_edge.get("strike", strike_val)
                if not self._passes_entry_gates(slug, chosen_edge["best_side"], terms,
                                                gate_strike, spot, hours_left,
                                                sigma=chosen_edge.get("vol")):  # reviewed: entry cushion uses the edge's gate strike, not the raw scalar strike
                    return None
                # R6+Expiry: integrate expiry_core for final-60s dynamic confidence,
                # 15s cutoff, promo coefficient (0.02085 before 2026-12-30, 0.0695 after),
                # and per-fill banker-rounded net EV gate (>=5c minimum).
                # Only gate markets with a real endDate (event-driven, not perpetual).
                # 2026-12-14: the CRY category check dropped - the venue labels
                # the commodity 15m updown markets "finance" (Xi audit); the
                # slug pattern itself is the family filter.  # reviewed: dropped CRY Eq — the venue labels commodity 15m markets "finance" (Xi audit); slug is the family filter
                _expiry_telemetry = None
                if end_date is not None and "updown-15m" in slug:  # reviewed: CRY Eq dropped - commodity 15m is "finance" per Xi audit; slug is the family filter
                    now_utc = datetime.now(timezone.utc)
                    secs_to_expiry = max(0.0, (hours_left or 0) * 3600)
                    # Dynamic threshold governs for final-60s candidates;
                    # bypass static MODEL_PROB_MIN floor so the linear 0.98->0.94 threshold takes effect.
                    # For t > 60s, fallback to MODEL_PROB_MIN within evaluate_expiry_candidate.
                    if secs_to_expiry < 15.0:
                        log.debug("Expiry gate: %s within 15s cutoff, rejecting", slug)
                        return None
                    threshold = get_expiry_min_prob(secs_to_expiry)
                    promo_active = polymarket_us_promo_active(now_utc)
                    taker_coeff = get_polymarket_us_taker_coeff(now_utc)
                    # Compute taker fee in dollars (polymarket_us_taker_fee returns dollars);
                    # net EV in dollars = edge_cents/100 - fee_dollars (single subtraction, not double-divided)
                    taker_fee_dollars = polymarket_us_taker_fee(1.0, chosen_edge["best_price"], now_utc)
                    fee_adjusted_net_ev = (chosen_edge["best_edge_cents"] / 100.0) - taker_fee_dollars
                    allowed, telemetry = evaluate_expiry_candidate(
                        venue='polymarket.us',
                        seconds_to_expiry=secs_to_expiry,
                        model_prob=side_prob,
                        fee_adjusted_net_ev=fee_adjusted_net_ev,
                        now_utc=now_utc,
                    )
                    if not allowed:  # reviewed: observability-only expiry count; no gate/size/flow change
                        self._reject("expiry", slug)
                        log.debug("Expiry gate rejected %s: %s", slug, telemetry.get('reason', 'unknown'))
                        return None
                    _expiry_telemetry = telemetry
                # Attach expiry telemetry to the opportunity for downstream audit/logging
                result = {

                    "slug": slug,
                    "question": market.get("question", slug),
                    "side": chosen_edge["best_side"],
                    "price": chosen_edge["best_price"],
                    "category": "crypto",
                    "symbol": symbol,
                    "cross_edge_cents": chosen_edge["best_edge_cents"],
                    # ref_prob is OUR side's win probability from here on
                    # (F-04 poly twin); the model's Up/long probability
                    # stays in crossvenue_edge.
                    "ref_prob": side_prob,
                    "spot": chosen_edge["spot"],
                    "strike": chosen_edge["strike"],
                    "end_date": end_date,
                    "hours_left": hours_left,
                    "event_slug": event_slug,
                    "source": chosen_edge.get("edge_source") or "crossvenue",
                    "kalshi_cdf_comparison": kalshi_cdf_edge is not None,
                    "range_lower": chosen_edge.get("range_lower"),
                    "range_upper": chosen_edge.get("range_upper"),
                    "depth_at_price": _depth_at_price(
                        slug, chosen_edge["best_side"], chosen_edge["best_price"]),
                }
                return result
        # Fallback branch has no model of its own: only trade markets a model can
        # score (crypto with strike + spot), unless PM_ALLOW_UNMODELLED=true (R6).
        modelable = bool(strike_val and spot and spot > 0)
        if not modelable and not getattr(config, "PM_ALLOW_UNMODELLED", False):
            self._reject("unmodelled_no_spot_strike", slug)  # reviewed: observability only - log + count for the cycle summary, no gate change
            return None

        long_p = None
        short_p = None

        # Check marketSides first for unambiguous side assignment
        market_sides = market.get("marketSides") or []
        for side_info in market_sides:
            p_val = side_info.get("price")
            if p_val is not None:
                try:
                    price_float = float(p_val)
                    is_long = side_info.get("long") is True or str(side_info.get("description")).lower() in ("yes", "long")
                    if is_long:
                        long_p = price_float
                        if short_p is None:
                            short_p = round(1.0 - long_p, 4)
                    else:
                        short_p = price_float
                        if long_p is None:
                            long_p = round(1.0 - short_p, 4)
                except (ValueError, TypeError):
                    pass

        # Fall back to outcomePrices if marketSides gave no quote
        if long_p is None or short_p is None:
            outcome_raw = market.get("outcomePrices")
            if not outcome_raw:
                self._reject("no_outcome_prices", slug)  # reviewed: observability only - log + count for the cycle summary, no gate change
                return None
            prices = []
            if isinstance(outcome_raw, str):
                try:
                    prices = json.loads(outcome_raw)
                except Exception:
                    self._reject("parse_error_outcome_prices", slug)  # reviewed: observability only - log + count for the cycle summary, no gate change
                    return None
            elif isinstance(outcome_raw, list):
                prices = outcome_raw

            if len(prices) == 1:
                try:
                    p0 = float(prices[0])
                    long_p = p0
                    short_p = round(1.0 - p0, 4)
                except (ValueError, TypeError):
                    return None
            elif len(prices) >= 2:
                try:
                    long_p = float(prices[0])
                    short_p = float(prices[1])
                except (ValueError, TypeError):
                    self._reject("bad_price_value", slug)  # reviewed: observability only - log + count for the cycle summary, no gate change
                    return None
            else:
                return None

        candidates = []
        # Check Long (Yes) favorite in profitable favorite band (80c-90c)
        # Research: Polymarket 80-90c band won 88.2% at 85.5c avg (+2.7 points, Mispria 12,365 windows)
        # 92c-99c band LOSES money (-2.56% at 90-97c, z=-5.09 per PolyTest 17,002 trades)
        if 0.80 <= long_p <= 0.90:
            candidates.append(("yes", long_p))

        # Check Short (No) favorite in profitable favorite band (80c-90c)
        if 0.80 <= short_p <= 0.90:
            candidates.append(("no", short_p))

        if not candidates:
            self._reject("no_candidates", slug)  # reviewed: observability only - log + count for the cycle summary, no gate change
            return None

        side, price = candidates[0]

        # Same strike-cushion gates as the cross-venue branch (R6).
        if not self._passes_entry_gates(slug, side, terms, strike_val, spot, hours_left,
                                        sigma=(cv_edge or {}).get("vol")):
            self._reject("entry_gates", slug)  # reviewed: observability only - log + count for the cycle summary, no gate change
            return None

        # ML fair-value confirmatory gate (opt-in via ML_MODEL_PATH).
        # Denies the entry when the ML model assigns too little probability
        # to the chosen side. A6 placement decision: the model is trained on
        # Kalshi 15-minute data, so it gates the FALLBACK path only; the
        # cross-venue main path is governed by its own edge/fee rules.
        # The row is only scored inside the training support; outside it (or
        # with no support metadata) the gate is skipped and logged — never a
        # silent pass.
        if (self.ml_model is not None and cv_edge is not None and long_p is not None
                and spot and strike_val and hours_left is not None):
            minutes_left = hours_left * 60.0
            support = getattr(self.ml_model, "support", None)
            asset = (symbol or "").upper()
            for suffix in ("USDT", "USD"):
                if asset.endswith(suffix):
                    asset = asset[: -len(suffix)]
            in_support = (
                isinstance(support, dict)
                and isinstance(support.get("minutes_left"), (list, tuple))
                and len(support["minutes_left"]) == 2
                and support["minutes_left"][0] <= minutes_left <= support["minutes_left"][1]
                and asset in [str(a).upper() for a in support.get("assets", [])]
            )
            if not in_support:
                log.info("ml_out_of_support %s: minutes_left=%.0f asset=%s support=%s",
                         slug, minutes_left, asset or "?", support)
            else:
                try:
                    sigma_min = self.adjusted_sigma / math.sqrt(525600.0)
                    row = {
                        "strike": strike_val,
                        "kalshi": long_p,        # venue YES mid price (Polymarket)
                        "fair": cv_edge["ref_prob"],  # GBM fair value
                        "spread": 0.0,
                    }
                    ml_p = self.ml_model.predict_proba(row, spot, sigma_min, minutes_left)
                    ml_side_p = ml_p if side == "yes" else (1.0 - ml_p)
                    ml_min = getattr(config, "ML_PROB_MIN", 0.50)
                    if ml_side_p < ml_min:
                        if getattr(config, "ML_SHADOW_MODE", True):
                            log.info(
                                "ML SHADOW %s: side_prob=%.3f < min=%.2f would_block=True "
                                "(ml_p=%.3f) — shadow mode non-blocking",
                                slug, ml_side_p, ml_min, ml_p)
                        else:
                            log.debug("ML gate denies %s: side_prob=%.3f < min=%.2f (ml_p=%.3f)",
                                      slug, ml_side_p, ml_min, ml_p)
                            return None
                except Exception as e:
                    log.debug("ML gate skipped for %s: %s", slug, type(e).__name__)

        # The fallback branch has no model of its own (R6): its price is the
        # venue's DISPLAYED quote, a level no BBO backs. A probability is
        # therefore either the model's own number or nothing at all - never a
        # substitute. Two consequences, both measured on the live unit:
        #   * cv_edge is None (no strike/spot/vol => the market cannot be
        #     scored): the candidate is REFUSED here rather than emitted, because
        #     the A2 re-check reads a missing ref_prob as 0.0 and would refuse
        #     it by construction (net_edge = (0 - fill_price) * 100 = -9x
        #     cents). Refusing is the honest form of that same outcome.
        #   * cv_edge is present: ref_prob is the model's own probability of the
        #     chosen side, via _own_side_prob, exactly as the BBO-backed branch
        #     computes it, so A2 judges the displayed quote against a real
        #     number instead of against zero.
        return {
            "slug": slug,
            "question": market.get("question", slug),
            "side": side,
            "price": price,
            "category": market.get("category", ""),
            "symbol": symbol,
            "spot": spot,
            "strike": strike_val,
            "end_date": end_date,
            "hours_left": hours_left,
            "event_slug": event_slug,
            # The model's Up/long probability, mapped onto our side; see
            # _own_side_prob. Was ABSENT before 38c103f, so every fallback
            # candidate died in the A2 re-check with side_prob=0.0000. With
            # cv_edge absent (only reachable when PM_ALLOW_UNMODELLED=true,
            # since :2577 already refuses unscoreable markets when it is off)
            # the market proceeds under the documented policy and carries NO
            # model number - never a zero dressed as one.
            "ref_prob": (_own_side_prob(cv_edge["ref_prob"], side)
                         if cv_edge is not None else None),
            "depth_at_price": _depth_at_price(slug, side, price),
            "source": "fallback",
        }

    def _passes_entry_gates(self, slug: str, side: str, terms: dict,
                            strike_val, spot, hours_left, sigma=None) -> bool:
        """Strike-cushion gates shared by both entry paths (R6).

        2% directional distance check (above/below markets) and the adaptive
        z-gate vs self.adjusted_min_z. Missing model inputs (strike/spot/hours)
        mean the gate cannot score the market, so it passes — the caller decides
        whether unmodelled markets may trade at all (PM_ALLOW_UNMODELLED).

        `sigma` is the annualized vol the caller's edge model used (A7); when
        omitted the gate falls back to self.adjusted_sigma.
        """
        if not (strike_val and spot and spot > 0):
            return True

        pct_distance = abs(spot - strike_val) / spot
        is_above_below = "above" in slug.lower() or terms.get("marketType") == "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW"
        if is_above_below:
            # NO on "BTC above K" needs spot >=2% BELOW strike; YES needs >=2% ABOVE.
            if side == "no" and (spot >= strike_val or pct_distance < 0.020):
                log.debug("Distance gate denies no %s (spot=%.2f strike=%.2f d=%.3f)",
                          slug, spot, strike_val, pct_distance)
                return False
            if side == "yes" and (spot <= strike_val or pct_distance < 0.020):
                log.debug("Distance gate denies yes %s (spot=%.2f strike=%.2f d=%.3f)",
                          slug, spot, strike_val, pct_distance)
                return False

        if hours_left is not None:
            minutes_left = hours_left * 60.0
            if minutes_left > 0:
                gate_sigma = float(sigma) if sigma else self.adjusted_sigma
                sigma_per_sqrt_min = gate_sigma / math.sqrt(525600.0)
                denom = sigma_per_sqrt_min * math.sqrt(minutes_left)
                if denom > 0:
                    z = abs(math.log(spot / strike_val)) / denom
                    if z < self.adjusted_min_z:
                        log.debug("Cushion z %.2f < min_z %.2f for %s — denying entry",
                                  z, self.adjusted_min_z, slug)
                        return False
        return True

    @staticmethod
    def compute_tier_size(total_balance: float) -> float:
        """Dynamic position sizing: 3% of total equity per window, re-anchored at each milestone.

        Implements the compounding ladder: per-window budget = 3% of total equity,
        which scales 100x at every milestone ($35->$100: $1.05; $100->$1K: $3.00;
        $1K->$10K: $30.00; $10K->$100K: $300.00; $100K->$1M: $3,000.00). The number
        of contracts is floor(budget / entry_price). No per-tier caps: the 3% rule is
        applied uniformly so milestone 4 sizes at $3,000 (not $2,000).
        """
        return round(total_balance * 0.03, 2)

    def execute_paper_trade(self, opp: dict, probe_size_fraction: float = 1.0) -> bool:
        """Size and execute a paper trade from the bankroll."""
        if not self._ledger_has_entry_capacity():
            log.warning("Ledger backlog full - refusing new entries")
            return False
        slug = opp["slug"]
        side = opp["side"]
        price = opp["price"]

        # Strategy override (NO ONLY): Polymarket "Down" is the NO side; never buy Up.
        if getattr(config, "NO_ONLY", True) and side == "yes":
            log.info("NO_ONLY: refusing YES (Up) entry on %s", slug)
            return False

        # Ruin halt (R4): no new entries until a manual --reset.
        if self.state.get("ruin_halted"):
            log.info("Ruin halt active — refusing new entries (manual --reset required)")
            return False
        if getattr(self, "_startup_ambiguous", False):
            log.warning("Unresolved startup order intent - refusing new entries")
            return False
        # N4: signed pause_entries command from n8n — no new entries.
        try:
            import control
            if control.STATE.pause_entries:
                log.info("Control pause active — refusing new entries")
                return False
        except Exception as e:
            log.debug("control pause check failed: %s", type(e).__name__)
        # A13: venue reconciliation mismatch — no new entries until manual --reset.
        if self.state.get("venue_recon_halted"):
            log.info("Venue reconcile mismatch halt active — refusing new entries (manual --reset required)")
            return False
        # Daily realized loss halt (R3): refuse new entries once today's realized
        # P&L reaches POLY_DAILY_LOSS_LIMIT_DOLLARS.
        if self._daily_loss_halted():
            log.info("Daily realized loss limit reached — refusing new entries until next day")
            return False
        # A3: refuse new entries if the fill model is disabled due to model mixing.
        if self.paper_fill_model is None:
            log.info("Fill model disabled (state mixes taker/maker models) — refusing new entries (--reset required)")
            return False

        # Check if already in this market — positions (paper fills) and
        # resting_orders (live maker orders) both count, so a live cycle can
        # not stack multiple orders on one slug (A3).
        if any(p["slug"] == slug for p in self.state["positions"]):
            return False
        if any(o.get("slug") == slug and o.get("state") == "resting"
               for o in self.state.get("resting_orders") or []):
            return False

        # Cap max concurrent open positions (default 25)
        if len(self.state["positions"]) >= getattr(self, "max_open_positions", 25):
            return False

        # Enforce 30% cash reserve floor
        total_mtm = sum(p.get("mtm_value", p.get("cost", 0.0)) for p in self.state["positions"])
        total_balance = round(self.state["cash"] + total_mtm, 2)
        min_cash_floor = total_balance * 0.30
        if self.state["cash"] <= min_cash_floor:
            return False

        # Enforce 3% max per window budget
        window_budget = self.state.get("window_budget", round(total_balance * 0.03, 2))
        window_spent = self.state.get("window_spent", 0.0)
        available_window_budget = max(0.0, window_budget - window_spent)
        if available_window_budget < 0.90:
            log.debug("Window budget exhausted ($%.2f / $%.2f spent)", window_spent, window_budget)
            return False

        # Sizing: strictly limited to remaining window budget and available cash
        available_cash = max(0.0, self.state["cash"] - min_cash_floor)
        max_trade_dollars = self.compute_tier_size(total_balance)
        max_trade_dollars = min(max_trade_dollars, available_window_budget, available_cash, round(total_balance * 0.03, 2))
        full_size_dollars = max_trade_dollars
        # Apply probe size fraction when calibrating after a halt (A1).
        max_trade_dollars = round(max_trade_dollars * probe_size_fraction, 4)
        if max_trade_dollars < 0.90:  # Allow 1 contract at 92-99c on starting $35 bankrolls
            # A1 probe deadlock: probing halves size, so on a small bankroll the
            # halved budget sits under one contract forever and no probe outcome
            # can ever settle the halt. One contract is the minimum expressible
            # unit; use it only when the un-probed size was affordable.
            if probe_size_fraction < 1.0 and int(full_size_dollars / price) >= 1:
                max_trade_dollars = round(price, 4)
            else:
                return False

        # Initial qty calculation (may be adjusted by sizing module later)
        qty = int(max_trade_dollars / price)
        if qty < 1:
            return False

        # Model the fill price and fee. Live orders always use the maker price
        # (price_for_maker_entry: bid + 1 tick, capped at ask - 1 tick) so a
        # post-only order never takes liquidity (A3). Paper mode uses the taker
        # fill (ask + slippage) by default; PM_PAPER_FILL_MODEL=maker records a
        # resting paper order instead of filling immediately.
        try:
            yes_bid, yes_ask = _bbo_for_slug(slug)
        except Exception:
            yes_bid, yes_ask = None, None
        # For YES side we need ask; for NO side we need bid (which gives NO ask = 1 - bid)
        if side == "yes":
            ask = yes_ask
            # Book is readable if we have the ask for YES side
            book = {"bbo": {"yes_bid": yes_bid, "yes_ask": yes_ask}} if yes_ask is not None else {}
        else:
            # NO side: need yes_bid to compute NO ask = 1 - yes_bid
            ask = round(1.0 - yes_bid, 4) if yes_bid is not None else None
            book = {"bbo": {"yes_bid": yes_bid, "yes_ask": yes_ask}} if yes_bid is not None else {}

        fill_price = None
        entry_fee = 0.0
        if getattr(self, "live_mode", False):
            # Live: always maker entry — never at or through the ask.
            maker_price = price_for_maker_entry(book, side)
            if maker_price is None:
                self.state["book_unreadable"] = int(self.state.get("book_unreadable", 0)) + 1
                refusal_class, refusal_detail = maker_refusal_reason(book, side)
                self._count_maker_refusal(refusal_class)
                self._save_state(self.state)
                log.info("A3 unreadable book for %s %s — skipping live maker order %s", slug, side, refusal_detail)
                return False
            fill_price = maker_price
            entry_fee = 0.0  # makers pay nothing
        elif self.paper_fill_model == "maker":
            # Paper maker: resting order at maker price (fills when the book
            # trades through; no fee). Never at or through the ask.
            maker_price = price_for_maker_entry(book, side)
            if maker_price is None:
                self.state["book_unreadable"] = int(self.state.get("book_unreadable", 0)) + 1
                refusal_class, refusal_detail = maker_refusal_reason(book, side)
                self._count_maker_refusal(refusal_class)
                self._save_state(self.state)
                log.info("A3 unreadable book for %s %s — skipping paper maker order %s", slug, side, refusal_detail)
                return False
            fill_price = maker_price
            entry_fee = 0.0  # no maker fee
        else:
            # Paper taker (default): fill at best ask + slippage ticks.
            fill_price = _fill_buy_price(price, ask)
            # A2: never fall back to the displayed mark when the book is unreadable.
            if fill_price is None:
                self.state["book_unreadable"] = int(self.state.get("book_unreadable", 0)) + 1
                self._save_state(self.state)
                log.info("A2 unreadable book for %s %s — skipping trade", slug, side)
                return False
            entry_fee = _taker_fee(qty, fill_price)

        # A2: re-check edge at the fill price, not the displayed mark. If the
        # edge no longer clears fee + margin after slippage, skip the trade.
        # opp["ref_prob"] is OUR side's win probability (see _own_side_prob).
        ref_prob = float(opp.get("ref_prob") or 0.0)
        net_edge_cents = (ref_prob - fill_price) * 100.0
        poly_taker = not self.live_mode and self.paper_fill_model != "maker"
        hurdle_cents = _execution_fee_cents(fill_price, poly_taker) + float(getattr(config, "PM_EDGE_MARGIN_CENTS", 0.5))
        if net_edge_cents < hurdle_cents:
            log.info(
                "A2 edge check failed at fill price: net_edge=%.1fc < hurdle=%.1fc "
                "(side_prob=%.4f fill_price=%.4f) — skipping %s %s",
                net_edge_cents, hurdle_cents, ref_prob, fill_price, slug, side)
            return False

        cost = round(qty * fill_price + entry_fee, 4)
        if cost > available_window_budget or cost > available_cash:
            return False

        # T15-40: Apply sizing policy from sizing.py (Kelly + depth + impact + correlated caps)
        try:
            # Calculate total exposure by asset
            current_exposure_by_asset = {}
            for p in self.state["positions"]:
                sym = p.get("symbol", "")
                if sym:
                    cost = p.get("mtm_value", p.get("cost", 0.0))
                    current_exposure_by_asset[sym] = current_exposure_by_asset.get(sym, 0.0) + cost
            
            # Get visible depth at executable price
            depth_at_price = float(opp.get("depth_at_price", 0.0) or 0.0)
            if depth_at_price <= 0.0:
                log.info("No executable depth for %s - skipping entry", slug)
                return False

            asset = _poly_asset(slug, opp.get("symbol", ""))
            db = _shared_exposure_db()
            if not _correlated_db(db):
                log.warning("Shared exposure API unavailable for %s - no order", slug)
                return False
            mode = "live" if self.live_mode else "dry"
            if not asset:
                log.warning("Unknown Poly asset for %s - no order", slug)
                return False
            pending = db.reconcile_correlated_reservations(mode)
            if pending is None:
                log.warning("Reservation lookup failed for %s - no order", slug)
                return False
            if any(p.get("ticker") == slug and p.get("mode") == mode
                   for p in pending):
                log.info("Matching ambiguous Poly intent blocks %s", slug)
                return False
            if not self._publish_exposure_snapshot(db, asset):
                log.warning("Exposure snapshot failed for %s - no order", slug)
                return False

            poly_bal = sizing.VenueBalance(
                venue="polymarket_us",
                cash=self.state["cash"],
                exposure=total_mtm,
                total=total_balance,
                timestamp=time.time()
            )
            
            # Determine series/asset from slug. The token before "-updown-"
            # is the coin (2026-12-14 live grammar: btc-updown-15m-... ->
            # btc; cpceth-updown-15m-... -> eth). The old substring checks
            # ("btc" in slug) would false-match any slug mentioning the
            # asset anywhere and missed xrp/metals entirely.
            series = ""
            m_series = re.search(r"([A-Za-z0-9]+)-updown-", slug)
            if m_series:
                series = m_series.group(1).upper()
            
            entry_price_cents = int(round(fill_price * 100))
            sizing_inputs = sizing.SizingInputs(
                kalshi_balance=None,
                polymarket_balance=poly_bal,
                win_prob=ref_prob,
                entry_price_cents=entry_price_cents,
                side=side,
                series=series,
                ticker=slug,
                depth_at_price=depth_at_price,
                current_exposure_by_asset=current_exposure_by_asset,
                resting_orders_value=(sum(float(o.get("cost", 0.0) or 0.0)
                                          for o in self.state.get("resting_orders") or []
                                          if o.get("state") == "resting")
                                      if self.live_mode else 0.0),
                paper=not self.live_mode,
                asset=asset,  # reviewed: explicit underlying asset injected by caller; overrides series/ticker derivation when non-empty
            )
            sizing_inputs.aggressive_fill = poly_taker
            sizing_result = sizing.calculate_sizing(sizing_inputs)
            
            # Apply the tighter of current max_trade_dollars and sizing result
            if sizing_result.size_dollars < max_trade_dollars - 1e-6:  # reviewed: sizing module provides final cap; only reduce if tighter
                old_max = max_trade_dollars
                max_trade_dollars = sizing_result.size_dollars
                log.info(
                    "SIZING CAP %s — $%.2f -> $%.2f (binding: %s)",
                    slug, old_max, max_trade_dollars,
                    ", ".join(sizing_result.constraints_binding)
                )
                
                # Recalculate qty with new max_trade_dollars
                qty = int(max_trade_dollars / fill_price)
                if qty < 1:
                    return False
        except Exception as e:
            log.warning("Sizing/DB module error for %s: %s", slug, type(e).__name__)
            return False

        # Recalculate cost with potentially updated qty
        cost = round(qty * fill_price + entry_fee, 4)
        if cost > available_window_budget or cost > available_cash:
            return False

        fill_price = None
        entry_fee = 0.0
        if getattr(self, "live_mode", False):
            # Live: always maker entry — never at or through the ask.
            maker_price = price_for_maker_entry(book, side)
            if maker_price is None:
                self.state["book_unreadable"] = int(self.state.get("book_unreadable", 0)) + 1
                refusal_class, refusal_detail = maker_refusal_reason(book, side)
                self._count_maker_refusal(refusal_class)
                self._save_state(self.state)
                log.info("A3 unreadable book for %s %s — skipping live maker order %s", slug, side, refusal_detail)
                return False
            fill_price = maker_price
            entry_fee = 0.0  # makers pay nothing
        elif self.paper_fill_model == "maker":
            # Paper maker: resting order at maker price (fills when the book
            # trades through; no fee). Never at or through the ask.
            maker_price = price_for_maker_entry(book, side)
            if maker_price is None:
                self.state["book_unreadable"] = int(self.state.get("book_unreadable", 0)) + 1
                refusal_class, refusal_detail = maker_refusal_reason(book, side)
                self._count_maker_refusal(refusal_class)
                self._save_state(self.state)
                log.info("A3 unreadable book for %s %s — skipping paper maker order %s", slug, side, refusal_detail)
                return False
            fill_price = maker_price
            entry_fee = 0.0  # no maker fee
        else:
            # Paper taker (default): fill at best ask + slippage ticks.
            fill_price = _fill_buy_price(price, ask)
            # A2: never fall back to the displayed mark when the book is unreadable.
            if fill_price is None:
                self.state["book_unreadable"] = int(self.state.get("book_unreadable", 0)) + 1
                self._save_state(self.state)
                log.info("A2 unreadable book for %s %s — skipping trade", slug, side)
                return False
            entry_fee = _taker_fee(qty, fill_price)

        # A2: re-check edge at the fill price, not the displayed mark. If the
        # edge no longer clears fee + margin after slippage, skip the trade.
        # opp["ref_prob"] is OUR side's win probability (see _own_side_prob).
        ref_prob = float(opp.get("ref_prob") or 0.0)
        net_edge_cents = (ref_prob - fill_price) * 100.0
        poly_taker = not self.live_mode and self.paper_fill_model != "maker"
        hurdle_cents = _execution_fee_cents(fill_price, poly_taker) + float(getattr(config, "PM_EDGE_MARGIN_CENTS", 0.5))
        if net_edge_cents < hurdle_cents:
            log.info(
                "A2 edge check failed at fill price: net_edge=%.1fc < hurdle=%.1fc "
                "(side_prob=%.4f fill_price=%.4f) — skipping %s %s",
                net_edge_cents, hurdle_cents, ref_prob, fill_price, slug, side)
            return False

        cost = round(qty * fill_price + entry_fee, 4)
        if cost > available_window_budget or cost > available_cash:
            return False

        # A5: correlated exposure caps — reject entries that would breach
        # per-asset, per-expiry-window, or same-direction limits.
        symbol = opp.get("symbol") or ""
        end_date = opp.get("end_date") or "unknown"
        side = opp["side"]

        asset_exposure = exposure_by_asset(self.state)
        new_asset_total = asset_exposure.get(symbol, 0.0) + cost
        asset_cap = total_balance * float(getattr(config, "PM_MAX_EXPOSURE_PCT_PER_ASSET", 0.25))
        if new_asset_total > asset_cap:
            log.debug("A5 asset exposure cap - rejecting %s %s (amounts redacted)",
                      symbol, slug)
            return False

        expiry_exposure = exposure_by_expiry(self.state)
        new_expiry_total = expiry_exposure.get(end_date, 0.0) + cost
        expiry_cap = total_balance * float(getattr(config, "PM_MAX_EXPOSURE_PCT_PER_EXPIRY_WINDOW", 0.25))
        if new_expiry_total > expiry_cap:
            log.debug("A5 expiry exposure cap - rejecting %s (amounts redacted)",
                      slug)
            return False

        if float(getattr(config, "PM_MAX_EXPOSURE_PCT_SAME_DIRECTION", 0.0)) > 0:
            dir_exposure = exposure_by_direction(self.state)
            new_dir_total = dir_exposure.get(side, 0.0) + cost
            dir_cap = total_balance * float(getattr(config, "PM_MAX_EXPOSURE_PCT_SAME_DIRECTION", 0.0))
            if new_dir_total > dir_cap:
                log.debug("A5 direction exposure cap - rejecting %s %s (amounts redacted)",
                          side, slug)
                return False

        # J1: calculate good_till_time = min(now + TTL, market end)
        ttl_seconds = float(getattr(config, "POLY_RESTING_ORDER_TTL_SECONDS", 900))
        hours_left = opp.get("hours_left")
        now_dt = datetime.now(timezone.utc)
        good_till_time = None
        if hours_left is not None:
            market_end_dt = now_dt + timedelta(seconds=hours_left * 3600.0)
            good_till_dt = min(now_dt + timedelta(seconds=ttl_seconds), market_end_dt)
            good_till_time = good_till_dt.isoformat().replace("+00:00", "Z")

        order_id = None
        intent_id = f"poly-{uuid.uuid4().hex[:16]}"
        dollar_risk = float(cost)
        mode = "live" if self.live_mode else "dry"
        try:
            intent_kwargs = dict(
                order_id=intent_id,
                ticker=slug,
                side=side,
                price_cents=int(round(fill_price * 100)),
                contracts=float(qty),
                dollar_risk=dollar_risk,
                venue="polymarket_us",
                mode=mode,
            )
            intent_kwargs.update(
                asset=asset,
                correlated_cap_pct=float(getattr(
                    config, "POLY_CORRELATED_EXPOSURE_PCT", 0.20)),
            )
            # S-15's root cause, MEASURED and FIXED here: the correlated-exposure
            # reservation in record_order_intent() reads venue_exposure_snapshots
            # and requires BOTH venues' rows fresh within
            # max_snapshot_age_seconds (5.0s default, local_db._fresh_snapshots:
            # `0 <= now - source_ts <= max_age`, and `set(snapshots) !=
            # set(SHARED_EXPOSURE_VENUES)` -> None). The snapshot published ~178
            # lines earlier at the pre-order check was therefore STALE by the time
            # the intent write ran, and a stale row makes record_order_intent
            # return False -> the order is REFUSED. PROVEN directly against a real
            # LocalDB: fresh -> True, 2s elapsed -> True, 6s elapsed -> False.
            # So a slow disk does not merely add latency - it makes the
            # correlated-exposure check FAIL CLOSED and silently drop the order.
            # Refresh immediately before the write so the check reads current
            # data. This makes the cap check STRICTER (a fresher snapshot), not
            # looser: the exposures/cash it carries are the same state, only the
            # timestamp moves. A failure here is still fatal to the order, because
            # an unknown exposure is exactly what the reservation exists to catch.
            if _correlated_db(db) and not self._publish_exposure_snapshot(db, asset):
                log.warning("Pre-intent exposure snapshot failed for %s - no order", slug)
                return False
            recorded = db.record_order_intent(**intent_kwargs)
        except Exception as e:
            log.warning("Order intent DB failed; no order for %s: %s",
                        slug, type(e).__name__)
            return False
        if not recorded:
            log.warning("Order intent rejected for %s - no order", slug)
            return False

        # Reservation is durable before preview/create. Explicit preview
        # rejection releases; any ambiguous outcome remains pending.
        valid = self.preview_order(
            slug, side, fill_price, qty, good_till_time=good_till_time)
        if not valid:
            if _correlated_db(db):
                db.release_correlated_reservation(
                    intent_id, venue_status="preview_rejected")
            elif self.live_mode:
                db.cancel_order_intent(
                    intent_id, venue_status="preview_rejected")
            return False

        if getattr(self, "live_mode", False):
            # preview_order above validated the order at fill_price; place at the
            # same price so the booked resting record matches the venue quote.
            _sent_t0 = time.monotonic()
            try:
                resp = polymarket_us_client.place_maker_order(
                    slug, side, fill_price, qty, preview=False,
                    good_till_time=good_till_time, client_order_id=intent_id)
            except polymarket_us_client.PolymarketOrderAmbiguous:
                log.warning("Live order outcome ambiguous for %s; intent %s remains pending",
                            slug, intent_id)
                return False
            self._record_order_sent(_sent_t0)
            if not resp or not resp.get("id"):
                # Definitive failure — mark intent as failed and release cash
                if _correlated_db(db):
                    db.release_correlated_reservation(
                        intent_id, venue_status="failed_placement")
                else:
                    db.cancel_order_intent(intent_id, venue_status="failed_placement")
                log.warning("Live order placement failed for %s %s @ %.2f (intent %s marked failed)",
                            slug, side, fill_price, intent_id)
                return False
            order_id = resp.get("id")
            # Confirm the intent with the venue order ID
            if _correlated_db(db):
                db.confirm_order_intent(
                    intent_id, venue_order_id=order_id, venue_status="resting")
            else:
                db.confirm_order_intent_by_ticker(
                    slug, side, venue_order_id=order_id, venue_status="resting")
            log.info("Live maker order placed: %s (id=%s, intent=%s)", slug, order_id, intent_id)
            emit_event("poly_us_trader", "order.placed",
                       {"slug": slug, "order_id": order_id, "intent_id": intent_id, "side": side,
                        "price": float(fill_price), "qty": int(qty),
                        "good_till_time": good_till_time},
                       key=f"order.placed:{order_id}")

        if getattr(self, "live_mode", False):
            # Live mode: book the position only after a confirmed fill. The order
            # sits in a `resting` record with cash reserved until reconciliation
            # confirms the fill (R3). trades_count increments on that confirmed
            # fill (A13), not here at placement.
            with self._guard_lock:
                self.state["cash"] = round(self.state["cash"] - cost, 4)
                self.state["window_spent"] = round(window_spent + cost, 4)
                self.state.setdefault("resting_orders", []).append({
                    "order_id": order_id,
                    "client_order_id": intent_id,
                    "slug": slug,
                    "question": opp["question"],
                    "side": side,
                    "price": fill_price,
                    "qty": qty,
                    "cost": cost,
                    "fee": entry_fee,
                    "source": opp.get("source", ""),
                    "category": opp.get("category", ""),
                    "symbol": symbol,
                    "end_date": end_date,
                    "event_slug": opp.get("event_slug", ""),
                    "strike": opp.get("strike"),
                    "spot": opp.get("spot"),
                    "above_market": ("above" in str(slug).lower()),
                    "state": "resting",
                    "placed_at": datetime.now(timezone.utc).isoformat(),
                    "window_ts": self.state.get("current_window_ts"),
                    "good_till_time": good_till_time,
                })
            # D2: record the resting order in the local poly DB (best-effort).
            try:
                pdb = self._poly_db()
                if pdb is not None:
                    pdb.record_order({
                        "id": order_id, "ts": datetime.now(timezone.utc).isoformat(),
                        "slug": slug, "side": side, "action": "buy", "qty": qty,
                        "price": fill_price, "cost": cost, "fee": entry_fee,
                        "status": "resting",
                    })
            except Exception as e:
                log.debug("Poly DB resting-order record failed: %s", type(e).__name__)
            log.info("Live maker order resting: %s (id=%s) — cash reserved, position booked on confirmed fill",
                     slug, order_id)
        elif self.paper_fill_model == "maker":
            # Paper maker model: do not fill immediately. Record a resting
            # paper order; it fills only when a later book observation trades
            # through the resting price within the order TTL (A3).
            _sent_t0 = time.monotonic()
            with self._guard_lock:
                self.state["cash"] = round(self.state["cash"] - cost, 4)
                self.state["window_spent"] = round(window_spent + cost, 4)
                self.state["trades_count"] += 1
                # Paper orders have no venue id; synthesize a deterministic one so
                # the local DB can link orders/fills/settlements (D2).
                book_id = order_id or f"paper:{self.state.get('current_window_ts')}:{slug}:{side}:{int(qty)}"
                self.state.setdefault("resting_orders", []).append({
                    "order_id": book_id,
                    "client_order_id": intent_id,
                    "slug": slug,
                    "question": opp["question"],
                    "side": side,
                    "price": fill_price,
                    "qty": qty,
                    "cost": cost,
                    "fee": entry_fee,
                    "source": opp.get("source", ""),
                    "category": opp.get("category", ""),
                    "symbol": symbol,
                    "end_date": end_date,
                    "event_slug": opp.get("event_slug", ""),
                    "strike": opp.get("strike"),
                    "spot": opp.get("spot"),
                    "above_market": ("above" in str(slug).lower()),
                    "state": "resting",
                    "placed_at": datetime.now(timezone.utc).isoformat(),
                    "window_ts": self.state.get("current_window_ts"),
                    "paper_fill_model": "maker",
                    "good_till_time": good_till_time,
                })
            self._record_order_sent(_sent_t0)
            # D2: record the resting order in the local poly DB (best-effort).
            try:
                pdb = self._poly_db()
                if pdb is not None:
                    pdb.record_order({
                        "id": book_id, "ts": datetime.now(timezone.utc).isoformat(),
                        "slug": slug, "side": side, "action": "buy", "qty": qty,
                        "price": fill_price, "cost": cost, "fee": entry_fee,
                        "status": "resting",
                    })
            except Exception as e:
                log.debug("Poly DB resting-order record failed: %s", type(e).__name__)
            log.info("Paper maker order resting: %s (id=%s) — fills when the book trades through",
                     slug, order_id)
            emit_event("poly_us_trader", "order.placed",
                       {"slug": slug, "order_id": order_id or "paper", "side": side,
                        "price": float(fill_price), "qty": int(qty),
                        "amounts_redacted": True},
                       key=f"order.placed:paper:{slug}:{self.state.get('current_window_ts')}:{side}:{int(qty)}")
        else:
            # Paper taker mode (default): fill modelled at BBO (R5), position booked immediately.
            _sent_t0 = time.monotonic()
            self.state["cash"] = round(self.state["cash"] - cost, 4)
            self.state["window_spent"] = round(window_spent + cost, 4)
            self.state["trades_count"] += 1
            pos = {
                "slug": slug,
                "question": opp["question"],
                "side": side,
                "price": fill_price,
                "fill_price": fill_price,
                "displayed_price": price,
                "fee": entry_fee,
                "source": opp.get("source", ""),
                "qty": qty,
                "cost": cost,
                "order_id": order_id,
                "client_order_id": intent_id,
                "category": opp.get("category", ""),
                "symbol": symbol,
                "end_date": end_date,
                "event_slug": opp.get("event_slug", ""),
                "opened_at": datetime.now(timezone.utc).isoformat(),
                "paper_fill_model": "taker",
            }
            self.state["positions"].append(pos)
            self._record_order_sent(_sent_t0)
            # Paper taker: placed and filled at BBO — emit both.
            _paper_key = f"paper:{slug}:{self.state.get('current_window_ts')}:{side}:{int(qty)}"
            emit_event("poly_us_trader", "order.placed",
                       {"slug": slug, "order_id": order_id or "paper", "side": side,
                        "price": float(fill_price), "qty": int(qty),
                        "amounts_redacted": True},
                       key=f"order.placed:{_paper_key}")
            emit_event("poly_us_trader", "order.filled",
                       {"slug": slug, "order_id": order_id or "paper", "side": side,
                        "filled_qty": int(qty), "fill_price": float(fill_price)},
                       key=f"order.filled:{_paper_key}")
        # Task 2: record entry for rolling Brier calibration (model p, z, price band).
        try:
            minutes_left = opp.get("hours_left")
            minutes_left = minutes_left * 60.0 if minutes_left is not None else None
            sigma_per_sqrt_min = self.adjusted_sigma / math.sqrt(525600.0)
            denom = sigma_per_sqrt_min * math.sqrt(minutes_left) if minutes_left else 0.0
            spot = opp.get("spot")
            strike = opp.get("strike")
            z = (abs(math.log(spot / strike)) / denom
                 if (spot and strike and denom > 0) else None)
            self.cal_monitor.record_entry(
                slug=slug,
                side=side,
                price_dollars=fill_price,
                predicted_p=opp.get("ref_prob"),
                z=z,
                strike=strike,
                minutes_left=minutes_left,
                sigma=self.adjusted_sigma,
            )
        except Exception as e:
            log.debug("Calibration record_entry failed for %s: %s", slug, type(e).__name__)
        if (_correlated_db(db) and not self.live_mode
                and self.paper_fill_model != "maker"):
            db.confirm_order_intent(
                intent_id, venue_order_id=order_id or intent_id,
                venue_status="filled")
        self._save_state(self.state)
        if _correlated_db(db) and not self._publish_exposure_snapshot(db, asset):
            log.warning("Post-order exposure snapshot failed for %s", slug)

        edge_tag = f" [CrossEdge: {opp['cross_edge_cents']:+.1f}c]" if "cross_edge_cents" in opp else ""
        log.info("PAPER BUY [%s] %s | %s %dx (amounts redacted)%s",
                 opp.get("category", "gen"), slug, side.upper(), qty, edge_tag)
        self._append_ledger({
            "event": "open",
            "slug": slug,
            "side": side,
            "qty": qty,
            "price": fill_price,
            "cost": cost,
            "fee": entry_fee,
            "source": opp.get("source", ""),
            "cash_after": self.state["cash"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        return True

    # ── L5: resting-order guard callbacks ───────────────────────────

    def _guard_feed_age(self) -> Optional[float]:
        """Seconds since the stream last delivered; None when no stream is
        expected (REST fallback mode — dead-man switch stays off)."""
        stream = poly_us_stream.get_poly_stream()
        if stream is None or not stream.has_credentials():
            return None
        return time.time() - float(getattr(stream, "last_message_at", time.time()))

    def _guard_halt_active(self) -> bool:
        """Entries are halted: ruin, venue-recon, daily-loss or a signed
        pause_entries command (memory or persisted). Read-only — no day-rollover side effects.
        
        J5: Uses in-memory cached pause_entries (refreshed every 250ms by
        background thread) instead of hitting the database on every tick."""
        if self.state.get("ruin_halted") or self.state.get("venue_recon_halted"):
            return True
        if self.state.get("daily_loss_halted"):
            return True
        # J5: Read from in-memory cache (refreshed by background thread)
        # Gracefully handle missing cache (e.g., in tests or early init)
        try:
            if hasattr(self, "_pause_cache_lock") and hasattr(self, "_pause_cache"):
                with self._pause_cache_lock:
                    if self._pause_cache.get("paused"):
                        return True
        except Exception:
            pass
        # Also check in-memory control state (peer pause via control inbox)
        try:
            import control
            return bool(control.STATE.pause_entries)
        except Exception:
            return False

    def _guard_cancel_order(self, o: dict, reason: str) -> bool:
        """Cancel one resting order for the guard. Paper: bookkeeping only.
        Live: venue cancel first — False leaves the order resting and the
        guard retries next tick. H7: the venue call runs OUTSIDE the guard
        lock; the state mutation takes the lock briefly and re-checks the
        order is still resting (the cycle may have resolved it meanwhile)."""
        oid = o.get("order_id")
        slug = o.get("slug", "")
        if self.live_mode:
            try:
                ok = polymarket_us_client.cancel_order(oid, slug)
            except Exception as e:
                log.warning("Guard cancel %s failed: %s", oid, type(e).__name__)
                return False
            if not ok:
                log.info("Guard cancel %s on %s refused by venue — retry next tick", oid, slug)
                return False
        with self._guard_lock:
            if o.get("state") != "resting":
                return False  # already resolved by the cycle
            o["state"] = "cancelled"
            self._release_reservation(o, "cancelled")
            release_cost = float(o.get("cost", 0.0) or 0.0)
            self.state["cash"] = round(self.state["cash"] + release_cost, 4)
            self.state["window_spent"] = max(0.0, round(
                float(self.state.get("window_spent", 0.0) or 0.0) - release_cost, 4))
            log.info("Guard cancel %s on %s (%s) — reserved cash released", oid, slug, reason)
            self.state["resting_orders"] = [x for x in self.state.get("resting_orders") or []
                                             if x.get("state") == "resting"]
        try:
            self._save_state(self.state)
        except Exception as e:
            log.warning("Guard state save failed (non-fatal): %s", type(e).__name__)
        return True

    def cycle(self):
        """Run one full cycle."""
        self._cycle_requests = 0
        _poll_reset()  # reviewed: accounting only - the S-42 polled register

        # S-43: if ruin halt is already latched at cycle start, attempt auto-reset
        # when the hard gate holds (dry-run + no confirm-live flags).  If the gate
        # fails, the halt remains latched and the cycle proceeds with halt active.
        if self.state.get("ruin_halted"):  # reviewed: S-43 cycle-start auto-reset gate
            if not self._try_auto_reset():
                # Gate failed — halt remains latched; cycle continues with halt active.
                log.debug("Cycle start: ruin halt auto-reset disabled by config, halt remains latched")
            else:
                # Auto-reset happened — state has been replaced for a fresh epoch.
                log.debug("Cycle start: ruin halt auto-reset fired, fresh epoch active")

        # B6: harvest real slugs from the venue first, so downstream
        # _bbo_for_slug calls can skip guesswork-enumerated slugs that 404.
        # list_pm_slugs returns a DISTINGUISHABLE source, so only a genuine
        # "listed" harvest fills the set; list_error / list_unavailable /
        # listed_empty leave it as it was rather than blanking it.
        try:
            from crossvenue import list_pm_slugs as _lp
            now = datetime.now(timezone.utc)
            listed: set = set()
            # 2026-12-14: widened from BTC/ETH to the full 15m updown family
            # (XRP + gold/silver/wti/natgas per Xi's audit); unknown assets
            # 404 -> source != "listed" -> safely skipped.
            for asset in ("BTC", "ETH", "XRP", "GOLD", "SILVER", "WTI", "NATGAS"):
                harvested, source = _lp(asset, now)
                if source == "listed":
                    listed.update(harvested)
            if listed:
                _real_slugs.clear()
                _real_slugs.update(listed)
        except Exception:
            log.debug("Harvest of real slugs failed")
        self.state["cycles"] = int(self.state.get("cycles", 0) or 0) + 1
        # Sweep the MemPalace inbox for task.request events addressed to this agent.
        # M1: bridge.drain_tasks() reads from the inbound subscriber queue
        # (non-blocking, under 1ms).
        self._sweep_mempalace_tasks()
        # N4: drain signed control commands from the shared local inbox.
        _drain_control_commands(self.state)
        markets = self.scan_markets()
        market_map = {m["slug"]: m for m in markets if "slug" in m}

        # L4/S-34: track all position and resting-order slugs with the WebSocket
        # stream so price updates are pushed instead of polled. Missing
        # credentials or a disconnected stream degrades to REST fallback.
        # S-34: ONE batched call instead of one track() per slug - the venue
        # allows 10 subscription requests per connection and a per-slug track
        # spends 5, so the old loop burned the budget on ~2 symbols and the
        # ladder's BBO kept falling back to REST.
        own_slugs = [p["slug"] for p in self.state.get("positions", [])]
        own_slugs += [o.get("slug", "") for o in self.state.get("resting_orders") or []
                      if o.get("state") == "resting" and o.get("slug")]
        stream = poly_us_stream.get_poly_stream()
        if stream is not None and stream.has_credentials():
            # S-73: POLY_STREAM_ENABLED gating — only track when explicitly
            # enabled in DRY mode; fail-closed: when disabled, skip tracking
            # and let _bbo_for_slug fall through to REST (identical to today).
            if config.DRY_RUN and POLY_STREAM_ENABLED:
                stream.track_batch(own_slugs, private=True)

        # Ensure market data is available for all open positions. A8: the
        # parent event slug comes from the market payload field stored on the
        # position at entry time (`eventSlug`), never from re-parsing the
        # market slug (the venue's slug format is not a contract).
        missing_slugs = [p["slug"] for p in self.state.get("positions", []) if p["slug"] not in market_map]
        if missing_slugs:
            positions_by_slug = {p.get("slug"): p for p in self.state.get("positions", [])}
            events_to_fetch = {
                positions_by_slug[s].get("event_slug")
                for s in missing_slugs
                if positions_by_slug.get(s) and positions_by_slug[s].get("event_slug")
            }
            for ev_slug in events_to_fetch:
                try:
                    self._note_request(1)
                    ev_full = polymarket_us_client.get_event_by_slug(ev_slug)
                    for m in ev_full.get("event", {}).get("markets", []):
                        m_slug = m.get("slug")
                        if m_slug:
                            market_map[m_slug] = m
                except Exception as e:
                    # A13: was swallowed silently; a failed parent-event fetch
                    # hides a position from the book, so say so at WARNING.
                    log.warning("Failed to fetch event %s for missing market data: %s", ev_slug, type(e).__name__)
            # For any still missing, fetch individually with spacing
            for s in missing_slugs:
                if s not in market_map:
                    try:
                        self._note_request(1)
                        fresh_m = polymarket_us_client.get_market_by_slug(s)
                        if fresh_m and isinstance(fresh_m, dict):
                            m_data = fresh_m.get("market") or fresh_m
                            if m_data and "slug" in m_data:
                                market_map[s] = m_data
                    except Exception as e:
                        log.warning("Failed to fetch market %s even after parent event lookup: %s", s, type(e).__name__)

        self.check_settlements(market_map)

        # S-73: log WS trial metrics for Hermes review (DRY-only, no LIVE impact)
        _poly_ws_metrics_log()

        # Live mode: reconcile resting orders against venue fills (R3) — book
        # only confirmed filled quantity, cancel stale ones, release reserved cash.
        # H7: reconcile makes venue calls, so it must NOT hold the guard lock;
        # each state mutation takes the lock briefly inside reconcile.
        if self.live_mode:
            self.reconcile_live_orders()
            # A13: periodic venue-vs-state reconciliation (balance + positions).
            every = int(getattr(config, "POLY_VENUE_RECON_EVERY_CYCLES", 20) or 0)
            if every > 0:
                left = int(getattr(self, "_venue_recon_left", 1)) - 1
                if left <= 0:
                    self.reconcile_venue_state()
                    left = every
                self._venue_recon_left = left

        # Paper maker mode: fill resting paper orders when the book trades through
        # their resting price (no fee, maker fill).
        if not self.live_mode and self.paper_fill_model == "maker":
            with self._guard_lock:
                self.reconcile_paper_maker_orders(market_map)

        # L5: resting-order guard — one protection tick in-cycle as well as in
        # the fast loop, so --once smoke runs and the 15s cycle are both covered.
        if getattr(config, "POLY_RESTING_GUARD_ENABLED", True):
            self.resting_guard.evaluate()

        # In paper mode, rotate out any stale long-dated positions (>24h) to free cash for active intraday compounding
        now = datetime.now(timezone.utc)
        active_positions = []
        for pos in self.state.get("positions", []):
            slug = pos["slug"]
            m_info = market_map.get(slug)
            end_dt = market_end_dt(m_info) if m_info else None
            is_stale_long_dated = False
            if end_dt:
                h_left = (end_dt - now).total_seconds() / 3600.0
                if h_left > getattr(self, "max_hours_to_expiry", 24.0):
                    is_stale_long_dated = True
            # paper-only rotation: live positions must be closed at the venue,
            # never booked as a phantom exit (the venue still holds them).
            # NO_ONLY holds every position to settlement, so no rotation.
            if (is_stale_long_dated and not self.live_mode
                    and not getattr(config, "NO_ONLY", True)):
                # Exit at the venue bid with the same fee model — never at the
                # displayed mark (R5). Selling NO means its bid = 1 - YES ask.
                yes_bid, yes_ask = _bbo_for_slug(slug)
                current_mark = float(pos.get("current_price", pos["price"]))
                bid = yes_bid if pos["side"] == "yes" else (
                    round(1.0 - yes_ask, 4) if yes_ask is not None else None)
                exit_price = _fill_sell_price(current_mark, bid)
                exit_fee = _taker_fee(pos["qty"], exit_price)
                payout = round(exit_price * pos["qty"] - exit_fee, 4)
                pnl = round(payout - pos["cost"], 4)
                self.state["cash"] = round(self.state["cash"] + payout, 4)
                self.state["realized_pnl"] = round(self.state["realized_pnl"] + pnl, 4)
                self.state["lifetime_realized_pnl"] = round(
                    float(self.state.get("lifetime_realized_pnl", 0.0) or 0.0) + pnl, 4)
                self._track_daily_realized(pnl)  # <-- daily loss tracking
                log.info("ROTATED long-dated position %s (>24h; amounts redacted)",
                         slug)
                self._append_ledger({
                    "event": "rotate_exit",
                    "slug": slug,
                    "side": pos["side"],
                    "qty": pos["qty"],
                    "exit_price": exit_price,
                    "fee": exit_fee,
                    "payout": payout,
                    "pnl": pnl,
                    "source": pos.get("source", ""),
                    "cash_after": self.state["cash"],
                    "timestamp": now.isoformat(),
                })
            else:
                active_positions.append(pos)
        self.state["positions"] = active_positions

        # Compute mark-to-market valuation and unrealized P&L per position
        total_mtm = 0.0
        total_unrealized = 0.0
        for pos in self.state.get("positions", []):
            slug = pos["slug"]
            m_info = market_map.get(slug)
            cur_price = pos["price"]
            if m_info:
                # Check marketSides first for unambiguous side quote
                market_sides = m_info.get("marketSides") or []
                found_quote = False
                for s in market_sides:
                    p_val = s.get("price")
                    if p_val is not None:
                        try:
                            px = float(p_val)
                            is_long = s.get("long") is True or str(s.get("description")).lower() in ("yes", "long")
                            if is_long:
                                cur_price = px if pos["side"] == "yes" else round(1.0 - px, 4)
                                found_quote = True
                                break
                            else:
                                cur_price = px if pos["side"] == "no" else round(1.0 - px, 4)
                                found_quote = True
                                break
                        except Exception:
                            pass
                if not found_quote:
                    outcome_raw = m_info.get("outcomePrices") or []
                    if isinstance(outcome_raw, str):
                        try:
                            outcome_raw = json.loads(outcome_raw)
                        except Exception:
                            outcome_raw = []
                    if len(outcome_raw) == 1:
                        try:
                            long_p = float(outcome_raw[0])
                            cur_price = long_p if pos["side"] == "yes" else round(1.0 - long_p, 4)
                        except Exception:
                            pass
                    elif len(outcome_raw) >= 2:
                        try:
                            cur_price = float(outcome_raw[0]) if pos["side"] == "yes" else float(outcome_raw[1])
                        except Exception:
                            pass
            pos_mtm = round(cur_price * pos["qty"], 4)
            pos_unrealized = round(pos_mtm - pos["cost"], 4)
            pos["current_price"] = cur_price
            pos["mtm_value"] = pos_mtm
            pos["unrealized_pnl"] = pos_unrealized
            total_mtm += pos_mtm
            total_unrealized += pos_unrealized

        realized_pnl = float(self.state.get("realized_pnl", 0.0))
        total_pnl = round(realized_pnl + total_unrealized, 4)
        total_equity = round(self.state["cash"] + total_mtm, 2)

        # Ruin rule (R4, A13): evaluated on realized P&L and the drawdown of a
        # CONSERVATIVE, bid-based mark-to-market equity (what the venue would
        # pay right now), not the displayed mid. A trip HALTS entries and needs
        # a manual --reset; the bankroll is never auto-reset and positions are
        # never silently discarded. An unreadable book falls back to the
        # displayed price for that position only, so a venue hiccup cannot
        # fabricate a halt.
        con_mtm = 0.0
        for pos in self.state.get("positions", []):
            yes_bid, yes_ask = _bbo_for_slug(pos["slug"])
            bid = yes_bid if pos["side"] == "yes" else (
                round(1.0 - yes_ask, 4) if yes_ask is not None else None)
            if bid is None:
                bid = float(pos.get("current_price", pos["price"]) or pos["price"])
            con_mtm += round(bid * float(pos.get("qty", 0) or 0), 4)
        con_equity = round(self.state["cash"] + con_mtm, 2)

        peak = max(float(self.state.get("peak_equity", con_equity) or 0.0), con_equity)
        lifetime_drawdown = round(peak - con_equity, 4)
        self.state["peak_equity"] = round(peak, 4)
        self.state["max_drawdown"] = round(
            max(float(self.state.get("max_drawdown", 0.0) or 0.0), lifetime_drawdown), 4)
        # Ruin trigger uses the CURRENT EPOCH's peak, not the preserved lifetime
        # peak: a reset must not re-trip on pre-reset drawdown (epoch loop fix).
        epoch_peak = max(
            float(self.state.get("epoch_peak_equity", con_equity) or con_equity),
            con_equity,
        )
        drawdown = round(epoch_peak - con_equity, 4)
        self.state["epoch_peak_equity"] = round(epoch_peak, 4)
        self.state["epoch_max_drawdown"] = round(
            max(float(self.state.get("epoch_max_drawdown", 0.0) or 0.0), drawdown), 4)
        realized_loss = -float(self.state.get("realized_pnl", 0.0) or 0.0)
        if (not self.state.get("ruin_halted")
                and (realized_loss >= float(getattr(config, "POLY_RUIN_REALIZED_LOSS_DOLLARS", 10.0))
                     or drawdown >= float(getattr(config, "POLY_MAX_DRAWDOWN_DOLLARS", 15.0)))):
            # Attempt auto-reset first.  If the hard gate holds, _try_auto_reset()
            # will reset the state (epoch_id incremented, cash=$10K, ruin_halted=False)
            # and return True.  If the gate fails, it returns False and we fall
            # through to set ruin_halted latched below.
            if self._try_auto_reset():
                # Auto-reset happened — ruin_halted is now False for the new epoch.
                # The rest of the cycle continues with the fresh state.
                pass
            else:
                # Hard gate failed — latch the halt and log.
                self.state["ruin_halted"] = True
                self.state["ruin_events"] = int(self.state.get("ruin_events", 0) or 0) + 1
                log.error(
                    "RUIN HALT: loss/drawdown limit hit - no new entries until "
                    "a manual --reset (amounts redacted; lifetime stats preserved)")
                self._append_ledger({
                    "event": "ruin_halt",
                    "realized_loss": realized_loss,
                    "drawdown": drawdown,
                    "peak_equity": peak,
                    "timestamp": now.isoformat(),
                })

        self.state["unrealized_pnl"] = round(total_unrealized, 4)
        self.state["total_pnl"] = total_pnl

        # Track compounding milestones ($35, $100, $1K, $10K, $100K, $1M)
        milestones = [35.0, 100.0, 1000.0, 10000.0, 100000.0, 1000000.0]
        reached = self.state.setdefault("milestones_reached", [])
        for m in milestones:
            if total_equity >= m and m not in reached:
                reached.append(m)
                log.info("MILESTONE REACHED (equity/threshold redacted)")
                self._append_ledger({
                    "event": "milestone",
                    "milestone": m,
                    "total_equity": total_equity,
                    "cash": self.state["cash"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

        # Check 15-minute window transition (900 seconds)
        window_interval = getattr(self, "window_seconds", 900)
        current_window_ts = int(time.time() // window_interval) * window_interval
        window_dt = datetime.fromtimestamp(current_window_ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

        if self.state.get("current_window_ts") != current_window_ts:
            self.state["current_window_ts"] = current_window_ts
            self.state["current_window_name"] = window_dt
            self.state["window_budget"] = round(total_equity * 0.03, 2)
            self.state["window_spent"] = 0.0
            log.info("New Window [%s] (equity/budget redacted)", window_dt)

        self._save_state(self.state)

        # ── Task 2: continuous calibration monitor + circuit breaker ──
        snap = self.cal_monitor.snapshot_rolling()
        scale, self.adjusted_sigma, self.adjusted_min_z, drift = self.vol_scaler.scale(
            snap.get("rolling_brier"))
        halted, reason, probing = self.cal_monitor.circuit_breaker()
        self.calibration_halted = halted
        self.calibration_probing = probing
        self.calibration_reason = reason
        # M2: measured win rate per price band as KG facts (supersede on
        # change, invalidate when the band stops being measured).
        try:
            self._publish_calibration_facts(snap)
        except Exception as e:
            log.debug("calibration fact publish failed: %s", type(e).__name__)
        # A13: persist for --status (read-only) to report.
        self.state["a1_breaker"] = {"halted": bool(halted), "probing": bool(probing),
                                    "reason": str(reason or "")}
        band_gap = None
        if snap.get("price_band_92_99c"):
            band_gap = snap["price_band_92_99c"].get("calibration_gap_pp")
        log.info(
            "CALIBRATION rolling_brier=%s ece=%s trailing10_wr=%s "
            "band92_99_gap_pp=%s vol_scale=%s adj_sigma=%.4f adj_min_z=%.2f drift=%s -> %s",
            snap.get("rolling_brier"), snap.get("ece"),
            snap.get("trailing_10_win_rate"), band_gap,
            scale, self.adjusted_sigma, self.adjusted_min_z, drift, reason)

        # S-5: prune the ladder to the entry-cushion window before ANY BBO is
        # polled. market_map is untouched, so mark-to-market, settlements and
        # resting-order fills still see every discovered market; only the entry
        # funnel narrows.
        ladder, funnel = self._prune_ladder_outside_cushion(markets)
        self.state["ladder_funnel"] = funnel

        # S-34/S-46/S-48: subscribe the PRUNED ladder on the market-data stream
        # so the BBO/depth path is served by the stream instead of REST. Two
        # defects are fixed here, both measured on the trader's OWN socket
        # (/tmp/opencode/hb_s46stream_logs/after.txt):
        # (1) The list was built from `m.get("end_date")`, a key the merged
        #     /v1/markets rows DO NOT carry (they carry `endDate`), so every
        #     sort key was inf, the "soonest-expiry" sort was a stable no-op and
        #     the cap took the ladder in scan-insertion order - the yearly
        #     pricerange rows the ladder never prices - while every polled slug
        #     fell through to REST. market_end_dt is the single source of truth
        #     for a row's end time and already handles both keys.
        # (2) The cap was POLY_LADDER_TRACK_CAP=200, ~8x the S-48 firm-wide
        #     ingress budget (~24 symbols). Now the tracked set is own slugs
        #     first, then the soonest-closing ladder rows, inside
        #     POLY_STREAM_SYMBOL_BUDGET. Everything above the cap keeps
        #     _bbo_for_slug's REST fallback - never unpriced, only un-streamed.
        # MEASURED POST-FIX (24 symbols, lite+full): 132.9 msg/s on this socket
        # (66.4 lite / 66.5 full), sustained 30s, stayed connected; 12 symbols
        # gave 130.4 msg/s because the soonest rows are the fastest. So the
        # symbol count is NOT the lever that fits the 100 msg/s firm line - the
        # full channel is (24 symbols lite-only = 66.4 msg/s, inside it). The
        # budget stays env-tunable; the channel mix is a separate decision.
        # No gate, cap, sizing bound, admission rule, staleness contract or
        # LLM consensus gating is touched: this only decides WHERE the book
        # comes from, never which rows are polled or priced.
        if stream is not None and stream.has_credentials():  # reviewed: reads the stream's own tracked set; a stream without credentials never starts, and cycle() already degraded to REST without it
            _apply_ladder_stream_subscription(stream, ladder, own_slugs, funnel)

        opportunities = []
        for m in ladder:
            opp = self.evaluate_opportunity(m)
            if opp:
                opportunities.append(opp)

        # Option A observability (operator override 2026-12-18): per-class
        # INFO summary of this cycle's silent rejections — the census-visible
        # version of the DEBUG per-bracket lines. Summary only; the per-bracket
        # detail stays at DEBUG. No gate, sizing or risk change.
        for _cls, _n in sorted(self._reject_counts.items()):
            log.info("BRACKET_REJECT_SUMMARY class=%s n=%d", _cls, _n)
        self._reject_counts.clear()  # reviewed: summary emitted once per cycle; counter is observability-only

        # S-42: publish the MEASURED polled set beside the funnel that produced
        # it, so the identity can be checked instead of reconstructed. Every
        # polled slug is either in the pruned ladder (the funnel's own output)
        # or in the OWN branch (open positions + resting orders, which are
        # polled from market_map and are deliberately outside the ladder
        # prune). Anything else would be an unfunnelled path, and it is named
        # here by slug. Accounting only: no poll is added or removed.
        polled = _polled_snapshot()
        ladder_slugs = {m.get("slug") for m in ladder if m.get("slug")}
        outside = sorted(p for p in polled if p not in ladder_slugs)
        funnel["polled_distinct"] = len(polled)
        funnel["polled_in_pruned_ladder"] = len(polled & ladder_slugs)
        funnel["polled_not_in_pruned_ladder"] = len(outside)
        funnel["polled_own_branch"] = len([s for s in outside if s in set(own_slugs)])
        funnel["polled_unattributed"] = len([s for s in outside
                                              if s not in set(own_slugs)])
        funnel["polled_unattributed_slugs"] = [s for s in outside
                                               if s not in set(own_slugs)][:20]

        self.state["available_markets_count"] = len(markets)
        self.state["tradeable_brackets_count"] = len(opportunities)
        self._save_state(self.state)

        log.info(
            "PolyUS Cycle: Positions: %d | Available Markets: %d | "
            "Tradable Brackets: %d (balances/P&L redacted)",
            len(self.state["positions"]), len(markets), len(opportunities))

        current_slugs = {p["slug"] for p in self.state.get("positions", [])}
        new_opps = [opp for opp in opportunities if opp["slug"] not in current_slugs]

        # Prioritize opportunities closing soonest so settlements compound in real-time
        now_ts = time.time()

        def _opp_sort_key(opp):
            ed = opp.get("end_date") or ""
            if not ed:
                return float("inf")
            try:
                dt = datetime.fromisoformat(ed.replace("Z", "+00:00"))
                ts = dt.timestamp()
                # Deprioritize already-expired markets so active markets trade first
                if ts <= now_ts:
                    return float("inf")
                return ts
            except Exception:
                return float("inf")

        # Orch-RM reward-aware rerank (shadow layer): re-orders by calibrated
        # reward score, fail-open to base expiry order on any failure.
        new_opps = _orch_rm_rerank_opportunities(new_opps, _opp_sort_key)
        log.info(
            "Found %d high-certainty (80-90c fallback / 85-90c cross-venue) opportunity brackets (%d unheld)",
            len(opportunities), len(new_opps)
        )
        trades_placed = 0
        if self.calibration_halted and not self.calibration_probing:
            log.info("CALIBRATION HALTED: %s — no new entries this cycle", self.calibration_reason)
            # Shadow calibration: log candidates that passed gates but are skipped.
            for opp in new_opps:
                self.cal_monitor.shadow_log_candidate(
                    slug=opp["slug"], side=opp["side"], price=opp["price"],
                    predicted_p=opp.get("predicted_p", 0.0), z=opp.get("z", 0.0),
                    reason=self.calibration_reason,
                )
        else:
            probe_size = (
                config.CAL_PROBE_SIZE_FRACTION
                if (self.calibration_halted and self.calibration_probing)
                else 1.0
            )
            for opp in new_opps:
                if trades_placed >= 2:
                    break
                if self.execute_paper_trade(opp, probe_size_fraction=probe_size):
                    trades_placed += 1

        # A8: per-cycle request accounting — DEBUG always, WARNING over budget.
        # INFO once, with a stable prefix, so the S-6 per-IP budget probe
        # (tools/pmus_ip_budget_probe.py) can read this process's OWN count off
        # the journal instead of inferring it from httpx lines: the venue
        # publishes a 20 req/s PER-IP public ceiling shared by every process on
        # this host, and a locally-compliant 5 req/s pacer was measured getting
        # 429'd 31.8% of the time over 3h - so the share each process takes has
        # to be measurable, not assumed.
        requests = int(getattr(self, "_cycle_requests", 0))
        log.debug("cycle request count: %d", requests)
        log.info("PMUS_CYCLE_REQUESTS %d", requests)
        budget = getattr(config, "PM_REQUEST_BUDGET_PER_CYCLE", 40)
        if budget and requests > budget:
            log.warning("cycle request budget exceeded: %d > %d (PM_REQUEST_BUDGET_PER_CYCLE)",
                        requests, budget)

        try:
            db = _shared_exposure_db()
            if _correlated_db(db) and not self._publish_exposure_snapshot(db, ""):
                log.warning("Cycle exposure snapshot failed")
        except Exception as e:
            log.warning("Cycle exposure snapshot error: %s", type(e).__name__)

        # B19: operator visibility — classify and emit to the monitor webhook +
        # bot_state only on change plus a heartbeat. Never raises, never blocks
        # (n8n webhook is queued by the client).
        try:
            global _poly_state_reporter
            if _poly_state_reporter is None:
                _poly_state_reporter = report_state.StateReporter("poly_us", bot_state_key="reported_state:poly_us")
            try:
                dl_halted = self._daily_loss_halted()
            except Exception:
                dl_halted = bool(self.state.get("daily_loss_halted"))
            a1_halted = bool(getattr(self, "calibration_halted", False) and not getattr(self, "calibration_probing", False))
            halted = (bool(self.state.get("ruin_halted"))
                      or bool(self.state.get("venue_recon_halted"))
                      or dl_halted or a1_halted
                      or self.paper_fill_model is None)
            new_state = report_state.classify(halted=halted, degraded=not markets,
                                              traded=bool(trades_placed))
            # N3: halt/resume transitions, degraded and sync-lag alerts.
            reason = ("ruin" if self.state.get("ruin_halted")
                      else "venue_recon" if self.state.get("venue_recon_halted")
                      else "daily_loss" if dl_halted
                      else "calibration" if a1_halted else "halted")
            _prev_halted = self.state.get("_last_halted_seen")
            if _prev_halted is None:
                self.state["_last_halted_seen"] = bool(halted)
            elif bool(_prev_halted) != bool(halted):
                emit_event("poly_us_trader",
                           "risk.halt" if halted else "risk.resume",
                           {"reason": reason if halted else "ok"},
                           key=f"{'risk.halt' if halted else 'risk.resume'}:{datetime.now(timezone.utc):%Y-%m-%d}")
                if halted:
                    # M2: one durable drawer per breaker trip / risk halt.
                    try:
                        self._mp_halt_drawer(reason)
                    except Exception as e:
                        log.debug("halt drawer failed: %s", type(e).__name__)
                self.state["_last_halted_seen"] = bool(halted)
            if not markets:
                emit_event("poly_us_trader", "cycle.degraded",
                           {"degraded_sources": ["markets"]},
                           key="cycle.degraded")
            try:
                pdb = self._poly_db()
                if pdb is not None:
                    pdb.maybe_nightly_maintenance()  # D4: nightly backup+integrity
            except Exception:
                pass
            _poly_state_reporter.report(new_state,
                                        positions=len(self.state.get("positions", [])),
                                        markets=len(markets),
                                        a1_halted=a1_halted,
                                        ruin_halted=bool(self.state.get("ruin_halted")),
                                        daily_loss_halted=dl_halted,
                                        calibration_reason=self.calibration_reason or "")
        except Exception as e:
            log.warning("report_state hook failed (non-fatal): %s", type(e).__name__)

        # M2: MemPalace parity — heartbeat every cycle, operational
        # checkpoint every _MP_CHECKPOINT_EVERY cycles (queued, never blocking).
        try:
            bridge = _mp_bridge()
            if bridge is not None:
                bridge.heartbeat(int(self.state.get("cycles", 0) or 0))
                if (self.state.get("cycles", 0) or 0) % _MP_CHECKPOINT_EVERY == 0:
                    self._mp_checkpoint()
        except Exception as e:
            log.debug("MemPalace heartbeat/checkpoint failed: %s", type(e).__name__)

        # np4: markout/inventory tick — check pending markouts against current
        # book mids, then emit per-cycle maker-depth metrics (gated, dry-only).
        # Book mids prefer live stream depth (poly_us_stream.get_orderbook),
        # falling back to REST outcomePrices — the streaming depth consumer
        # per MAKER_DEPTH_DESIGN.md.
        try:
            if getattr(config, "MAKER_DEPTH_ENABLED", False):
                book_mid_by_market: dict[str, float] = {}
                stream = poly_us_stream.get_poly_stream()
                stream_connected = (
                    stream is not None and stream.is_connected()
                )
                now_ts = time.time()
                for slug, m_info in market_map.items():
                    mid = None
                    # Prefer live stream orderbook depth.
                    if stream_connected:
                        try:
                            ob = stream.get_orderbook(slug)
                            if ob is not None:
                                age = now_ts - float(ob.updated_at or 0.0)
                                if 0.0 <= age <= 5.0:
                                    best_bid = ob.yes_bids[0].price if ob.yes_bids else None
                                    best_ask = ob.yes_asks[0].price if ob.yes_asks else None
                                    if best_bid is not None and best_ask is not None:
                                        mid = round((best_bid + best_ask) / 2.0, 4)
                        except Exception:
                            pass
                    # Fall back to REST outcomePrices.
                    if mid is None:
                        outcome_raw = m_info.get("outcomePrices") or []
                        if isinstance(outcome_raw, str):
                            try:
                                import json as _json
                                outcome_raw = _json.loads(outcome_raw)
                            except Exception:
                                outcome_raw = []
                        if len(outcome_raw) >= 2:
                            try:
                                mid = round(
                                    (float(outcome_raw[0]) + float(outcome_raw[1])) / 2.0, 4)
                            except (TypeError, ValueError):
                                pass
                    if mid is not None:
                        book_mid_by_market[slug] = mid
                markout_recorder.tick(book_mid_by_market)
                summary = markout_recorder.cycle_summary()
                if summary.get("maker_depth", {}).get("enabled"):
                    emit_event("poly_us_trader", "maker_depth.cycle",
                               summary,
                               key=f"maker_depth.cycle:{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%S}")
        except Exception as e:
            log.debug("MarkoutRecorder cycle tick failed: %s", type(e).__name__)

        # L6: drain deferred ledger/DB writes at cycle end so the next cycle's
        # hot path starts with an empty outbox.
        self.flush_ledger(timeout=5.0)
        systemd_notify("WATCHDOG=1")


def acquire_instance_lock(lock_path: Path, attempts: int = 5, retry_delay: float = 1.0):
    """Take the single-instance lock (.lock_poly). Returns an fd that must stay
    open, or None when flock itself is unusable (non-fatal, logged).

    Contention after `attempts` retries exits non-zero: two traders sharing the
    state file and bankroll would double-book fills.
    """
    for attempt in range(attempts):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY)
        except OSError as e:
            log.warning("Instance lock %s unusable (%s) - proceeding without it", lock_path, type(e).__name__)
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
            if attempt < attempts - 1:
                log.warning("Lock %s held by another process — retrying in %.0fs (attempt %d/%d)",
                            lock_path, retry_delay, attempt + 2, attempts)
                time.sleep(retry_delay)
                continue
            log.error("Could not acquire lock %s after %d attempts — another instance running",
                      lock_path, attempts)
            raise SystemExit(1)
        except OSError as e:
            # flock unsupported on this filesystem (FUSE/overlay): non-fatal.
            log.warning("flock failed on %s (%s) - proceeding without instance lock", lock_path, type(e).__name__)
            os.close(fd)
            return None
    return None


def _read_state_for_status(state_file: Path, init_cash: float) -> dict:
    """A9: strictly read-only state load for --status.

    Never constructs clients, never saves state, never quarantines: an
    unreadable file is reported and left exactly where it is.
    """
    if state_file.exists():
        try:
            data = json.loads(state_file.read_text())
            if "cash" in data and "positions" in data:
                return data
            raise ValueError("state file missing required keys (cash/positions)")
        except Exception as e:
            print(f"state unreadable: {state_file} ({e})")
    else:
        print(f"state unreadable: {state_file} (not found)")
    return {"start_balance": init_cash, "cash": init_cash, "positions": [],
            "realized_pnl": 0.0, "unrealized_pnl": 0.0}


def _print_status(state: dict, init_cash: float) -> None:
    """Print operational counts and halt states, never monetary values."""
    positions = state.get("positions", [])
    print("=== Polymarket US Paper Trader ===")
    print("Total Equity: <redacted>")
    print(f"Open Positions: {len(positions)}")
    print(f"Available Markets: {state.get('available_markets_count', 0)}")
    print(f"Tradable Brackets: {state.get('tradeable_brackets_count', 0)}")
    print(f"Trades Count: {state.get('trades_count', 0)}")
    print(f"Settlements: {state.get('settlements_count', 0)}")
    print(f"Ruin Events: {state.get('ruin_events', 0)}")
    print(f"Ruin Halted: {bool(state.get('ruin_halted', False))}")
    a1 = state.get("a1_breaker") or {}
    print(f"A1 Calibration Breaker: {'HALTED' if a1.get('halted') else 'ok'} "
          f"(probing={bool(a1.get('probing'))}, reason={a1.get('reason') or 'none'})")
    print(f"Venue Reconcile: {'HALTED (mismatch)' if state.get('venue_recon_halted') else 'ok'}")
    assets = sorted({p.get("symbol", "") for p in positions if p.get("symbol")})
    print(f"A5 Exposure by asset: {', '.join(assets) or 'none'}")
    print("Balances, P&L, costs, milestones, and exposure amounts: <redacted>")


def _record_day0_snapshot() -> None:
    """Record the day-0 balance only in the protected local DB.

    Growth reporting references this row, never a prose/default balance.
    Never raises; paper mode uses state cash. Values are not logged or shared.
    """
    try:
        from local_db import get_local_db
        db = get_local_db()
        # reviewed: snapshot only when absent — first write wins, restart never overwrites day-0
        if db.get_day0_balance("polymarket") is not None:
            return
        import polymarket_us_client
        if os.environ.get("POLY_CONFIRM_LIVE") == "true" and "--live" in sys.argv:
            data = polymarket_us_client.get_account_balances()
            balance = polymarket_us_client.usd_cash_balance(data)
            source = "polymarket_us /v1/account/balances (live)"
        else:
            # A failed or non-numeric read must not create a false day-0
            # baseline: the first write wins forever, so skip and retry later.
            raw_cash = (_get_trader_state() or {}).get("cash")
            if (not isinstance(raw_cash, (int, float)) or isinstance(raw_cash, bool)
                    or not math.isfinite(raw_cash)):
                log.warning("T13-32: day-0 snapshot skipped: cash missing or non-finite")
                return
            balance = float(raw_cash)
            source = "poly_us_trader paper state cash"
        db.record_day0_balance("polymarket", balance, source)
        log.info("T13-32: day-0 balance snapshot recorded locally")
    except Exception as e:
        log.warning("T13-32: day-0 snapshot skipped: %s", type(e).__name__)


def _get_trader_state() -> dict:
    """Best-effort current paper state for the day-0 snapshot (paper mode)."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _load_persisted_pause() -> None:
    """H1: resume a persisted pause_entries command at startup.

    A restart must not silently un-pause the bot: the signed command is
    applied in-memory by cycle()'s drain, but only the row in local_db's
    control_state survives the restart. Never raises.
    """
    try:
        from local_db import get_local_db
        ps = get_local_db().get_control_state("pause_entries")
        if ps and ps.get("paused"):
            import control
            control.STATE.pause_entries = True
            log.warning("H1: resumed persisted pause_entries (paused_by=%s, reason=%s)",
                        ps.get("paused_by"), ps.get("reason"))
    except Exception as e:
        # fail closed: a signed pause we cannot read still means paused
        import control
        control.STATE.pause_entries = True
        log.error("H1: could not read persisted pause state (%s) — pausing "
                  "entries until an operator resumes", type(e).__name__)


def _drain_control_commands(state: dict) -> None:
    """N4: drain the signed control inbox (shared with the Kalshi trader).

    Used by cycle() and by the paused-at-startup wait, so a resume_entries
    command is applied without running a trading cycle. Never raises.
    """
    try:
        import control
        from local_db import get_local_db
        control.drain_and_apply(get_local_db(),
                                risk_halted=bool(state.get("ruin_halted")),
                                positions=state.get("positions") or {},
                                source="poly_us_trader")
        # Retention is triggered by latency writes, and poly never writes
        # one — without this call a poly-only host keeps every control row.
        get_local_db().maybe_prune()
    except Exception as e:
        log.warning("control drain failed: %s", type(e).__name__)


def _pause_entries_active() -> bool:
    """True while a signed pause_entries is in effect.

    The persisted local_db row is the source of truth: it is reconciled
    against (and overwrites) the in-memory flag on every call, so a peer
    draining the shared inbox first — or a stale flag either way — cannot
    desynchronise the gate. Fails closed when memory said paused and the
    row cannot be read; stays unpaused when memory was freshly loaded as
    unpaused (a transient read failure must not halt an unpaused boot).
    A resume whose persistence failed leaves a stale paused row, which
    keeps the gate closed until the DB recovers — control.py logs that
    condition at ERROR with instructions to re-issue the command.
    """
    try:
        import control
        mem = bool(control.STATE.pause_entries)
    except Exception:
        # The control module itself is unreadable — fail closed.
        return True
    try:
        from local_db import get_local_db
        ps = get_local_db().get_control_state("pause_entries")
    except Exception as e:
        log.error("Persisted pause read failed (%s) - %s", type(e).__name__,
                  "staying paused" if mem else "staying unpaused")
        return mem
    if ps is None or "paused" not in ps:
        return mem
    db = bool(ps.get("paused"))
    if db != mem:
        try:
            import control
            control.STATE.pause_entries = db
        except Exception:
            pass
    return db


def _wait_for_resume(trader, interval: float) -> bool:
    """Hold the process paused until an explicit resume_entries command.

    No trading cycles run while paused; the control inbox is drained (the
    sender allowlist and signature checks live in control.py) so resume_entries
    lifts the pause. Returns True when the pause was lifted, False when a stop
    signal arrived first.
    """
    log.warning("Paused at startup — waiting for resume")
    while not _stop_requested:
        if not _pause_entries_active():
            log.info("Resume received — starting trading cycles.")
            return True
        _drain_control_commands(trader.state)
        _sleep_with_watchdog(max(1.0, min(float(interval), 5.0)))
    log.info("Stop signal received while paused — not starting trading cycles.")
    return False


def _reconcile_pending_poly_intent(trader, db, pending: dict) -> bool:
    """Recover linked venue evidence without retrying create or mutating early."""
    mode = "live" if trader.live_mode else "dry"
    if pending.get("mode") != mode:
        return False
    intent_id = pending.get("order_id", "")
    slug = pending.get("ticker", "")
    side = pending.get("side", "")
    contracts = int(float(pending.get("contracts", 0) or 0))
    if contracts <= 0:
        return False
    try:
        order = polymarket_us_client.find_order_by_client_order_id(intent_id)
        if order is None:
            fill = polymarket_us_client.find_fill_by_client_order_id(
                intent_id, slug)
            if fill and fill.get("orderId"):
                fill_qty = float(
                    fill.get("qtyDecimal", fill.get("qty", 0)) or 0)
                held = trader._held_position_qty(slug)
                if (0 < fill_qty <= contracts and held is not None
                        and held >= fill_qty):
                    order = {
                        "id": fill["orderId"], "clientOrderId": intent_id,
                        "state": "ORDER_STATE_PARTIALLY_FILLED",
                        "filledQty": fill_qty,
                    }
    except Exception as e:
        log.warning("Pending Poly order lookup failed: %s", type(e).__name__)
        return False
    if not order or not order.get("id") or intent_id not in (
            order.get("clientOrderId"), order.get("client_order_id")):
        return False
    filled_qty = int(float(order.get("filledQty", 0) or 0))

    state = str(order.get("state", ""))
    if state not in {
            "ORDER_STATE_PENDING_NEW", "ORDER_STATE_NEW", "ORDER_STATE_OPEN",
            "ORDER_STATE_PENDING_REPLACE", "ORDER_STATE_PENDING_CANCEL",
            "ORDER_STATE_PENDING_RISK", "ORDER_STATE_PARTIALLY_FILLED",
            "ORDER_STATE_FILLED", "ORDER_STATE_CANCELLED",
            "ORDER_STATE_CANCELED", "ORDER_STATE_REJECTED",
            "ORDER_STATE_EXPIRED", "ORDER_STATE_FAILED"}:
        return False
    terminal = state in {
        "ORDER_STATE_CANCELLED", "ORDER_STATE_CANCELED",
        "ORDER_STATE_REJECTED", "ORDER_STATE_EXPIRED", "ORDER_STATE_FAILED",
    }
    if state == "ORDER_STATE_FILLED":
        filled_qty = contracts
    filled_qty = min(contracts, max(0, filled_qty))
    venue_order_id = order["id"]
    terminal_status = {
        "ORDER_STATE_CANCELLED": "cancelled",
        "ORDER_STATE_CANCELED": "cancelled",
        "ORDER_STATE_REJECTED": "rejected",
        "ORDER_STATE_EXPIRED": "expired",
        "ORDER_STATE_FAILED": "failed",
    }.get(state, "cancelled")
    if terminal and filled_qty == 0:
        return db.release_correlated_reservation(
            intent_id, venue_status=terminal_status) is True

    price = float(pending.get("price_cents", 0)) / 100.0
    fill_cost = round(filled_qty * price, 4)
    reserved_cost = float(pending.get("dollar_risk", 0.0) or 0.0)
    remaining_qty = 0 if terminal else contracts - filled_qty
    if terminal and filled_qty < contracts:
        venue_status = f"partial_fill_{terminal_status}"
    else:
        venue_status = "resting" if remaining_qty else "filled"
    if db.confirm_order_intent(
            intent_id, venue_order_id=venue_order_id,
            venue_status=venue_status) is not True:
        log.warning("Pending Poly confirmation failed for %s", intent_id)
        return False
    with trader._guard_lock:
        positions = trader.state.setdefault("positions", [])
        resting = trader.state.setdefault("resting_orders", [])
        if any(o.get("order_id") == venue_order_id
               or o.get("client_order_id") == intent_id
               for o in positions + resting):
            return True
        cash_cost = reserved_cost if remaining_qty else fill_cost
        trader.state["cash"] = round(trader.state["cash"] - cash_cost, 4)
        trader.state["window_spent"] = round(
            float(trader.state.get("window_spent", 0.0) or 0.0) + cash_cost, 4)
        record = {
            "order_id": venue_order_id,
            "client_order_id": intent_id,
            "slug": slug,
            "question": pending.get("question", ""),
            "side": side,
            "price": price,
            "fee": 0.0,
            "symbol": _poly_asset(slug),
            "placed_at": datetime.now(timezone.utc).isoformat(),
            "window_ts": trader.state.get("current_window_ts"),
        }
        if filled_qty:
            position = dict(record, qty=filled_qty, cost=fill_cost,
                            opened_at=record["placed_at"],
                            paper_fill_model="maker")
            positions.append(position)
            trader.state["trades_count"] = int(
                trader.state.get("trades_count", 0) or 0) + 1
        if remaining_qty:
            resting.append(dict(
                record, qty=remaining_qty,
                cost=round(reserved_cost - fill_cost, 4), state="resting"))
    trader._save_state(trader.state)
    asset = _poly_asset(slug)
    if asset:
        trader._publish_exposure_snapshot(db, asset)
    log.info("Recovered ambiguous Poly order %s without a duplicate create",
             venue_order_id)
    return True


def _reconcile_startup_poly_intents(trader, db) -> bool:
    trader._startup_ambiguous = True
    if not _correlated_db(db) or not callable(
            getattr(db, "get_pending_sends", None)):
        return False
    mode = "live" if trader.live_mode else "dry"
    try:
        if db.reconcile_correlated_reservations(mode) is None:
            return False
        pending = db.get_pending_sends()
        resolved = True
        for item in pending:
            if (item.get("venue") != "polymarket_us"
                    or item.get("mode") != mode):
                continue
            if not _reconcile_pending_poly_intent(trader, db, item):
                resolved = False
    except Exception as e:
        log.warning("Startup Poly reconciliation failed: %s", type(e).__name__)
        return False
    trader._startup_ambiguous = not resolved
    return resolved


def _prewarm_order_session(live_mode: bool) -> None:
    if not live_mode:
        return
    try:
        polymarket_us_client.prewarm()
    except Exception:
        pass


def _start_poly_stream(trader) -> None:
    """L4/S-7: start the Polymarket US WebSocket stream in BOTH dry and live.

    Parity (AGENTS.md 11b a) is ONE wiring. The public market-data channel is
    read-only and carries no orders, so the dry-run evidence plane is exactly
    where it belongs; a connected channel removes the per-slug BBO REST
    re-polling that dominates 429s. Only the adapter/credentials/namespace and
    log paths differ by mode - never the stream start, which is why this runs
    regardless of args.live. The private channel (orders/positions/balance) is
    inert in dry: no live orders exist there and reconcile_live_orders stays
    live-only (see cycle()), so starting it costs one connection and nothing
    else.
    """
    try:
        import poly_us_stream as _pus
        stream = _pus.get_poly_stream()
        if stream is not None and stream.has_credentials():
            # Order-state callback feeds reconcile_live_orders' stream cache;
            # a debug no-op in dry when no real orders exist.
            stream.set_order_callback(trader._on_order_update)
            stream.start()
            log.info("Polymarket US WebSocket stream started (public market-data + private orders/positions/balance)")
        else:
            # Only reached when no credentials are configured: naming the real
            # reason matters - a stale dry/live cause costs a false diagnosis.
            log.info("Polymarket US stream not started (no Polymarket US credentials configured; BBO falls back to REST)")
    except Exception as e:
        log.warning("Polymarket US stream unavailable (%s) - reconcile will fall back to REST", type(e).__name__)


def _configure_logging():
    """Attach console + rotating file handlers (B16 parity with trader.py).

    B16: a RotatingFileHandler creates/opens the log file and the parent
    directory is created, so this runs from main() - not at import time.
    The rotating handler bounds the dry log: the live unit's file reached
    199 MB unrotated (gamma hygiene sweep, 2026-12-05). Same config knobs
    (LOG_MAX_BYTES / LOG_BACKUP_COUNT) as the Kalshi trader.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.handlers.RotatingFileHandler(
                POLY_US_LOG_FILE, mode="a",
                maxBytes=config.LOG_MAX_BYTES,
                backupCount=config.LOG_BACKUP_COUNT),
        ],
    )


def main():
    _configure_logging()
    parser = argparse.ArgumentParser(description="Polymarket US Paper Trader ($35 Bankroll)")
    parser.add_argument("--once", action="store_true", help="Run single cycle and exit")
    parser.add_argument("--interval", type=int, default=15, help="Seconds between cycles (default 15)")
    parser.add_argument("--status", action="store_true", help="Show current paper state and exit")
    parser.add_argument("--reset", nargs="?", const=35.0, type=float, default=None, help="Reset paper bankroll to starting balance (default: 35.0)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Enable live trading mode (places real maker orders via Polymarket US API)")
    mode.add_argument("--dry", dest="live", action="store_false", help="Run in dry/paper mode (default)")
    parser.set_defaults(live=False)
    parser.add_argument("--import-legacy", action="store_true",
                        help="Import pre-D2 JSON state/JSONL ledgers into the local poly DB and exit")
    args = parser.parse_args()
    config.DRY_RUN = not args.live

    # R3: refuse --live unless POLY_CONFIRM_LIVE=true (exit non-zero).
    if args.live and not getattr(config, "POLY_CONFIRM_LIVE", False):
        log.error("Polymarket US paper mode --live requires POLY_CONFIRM_LIVE=true; refusing.")
        parser.print_help()
        sys.exit(2)

    # A live reset discards the book for positions the venue still holds.
    if args.live and args.reset is not None:
        log.error("--reset is paper-only; refusing to reset a live book.")
        sys.exit(2)

    init_cash = args.reset if args.reset is not None else 35.0

    # A9: --status is strictly read-only — no lock, no clients, no state
    # writes, no quarantine. It reads the file and prints, nothing else.
    if args.status:
        _print_status(_read_state_for_status(STATE_FILE, init_cash), init_cash)
        return

    # D2: one-shot legacy import — state JSON + JSONL ledgers, idempotent.
    if args.import_legacy:
        counts = get_poly_db("live" if args.live else "dry").import_legacy(
            STATE_FILE, LEDGER_FILE, CALIBRATION_FILE,
            mode="live" if args.live else "dry")
        print(json.dumps(counts, indent=2, sort_keys=True))
        return

    # Parity: a live start must not run a config that was never dry-validated.
    # Dry runs only warn so the reference can be established.
    if not config.validate_config_parity():
        raise SystemExit("Config hash parity check failed: refusing live start")

    # A9: take the single-instance lock BEFORE constructing the trader, whose
    # constructor loads, reconciles and saves the state file. A second instance
    # therefore cannot rewrite state on the way to losing the lock, and
    # --reset refuses immediately while a bot holds it.
    lock_fd = acquire_instance_lock(
        LOCK_FILE, attempts=1 if args.reset is not None else _LOCK_ATTEMPTS)
    trader = PolyUSPaperTrader(initial_cash=init_cash,
                               reset=args.reset is not None, live_mode=args.live)

    # J3: unresolved startup evidence blocks every new entry, not just one slug.
    try:
        db = _shared_exposure_db()
        _reconcile_startup_poly_intents(trader, db)
    except Exception as e:
        trader._startup_ambiguous = True
        log.warning("J3: reconcile pending_send failed: %s", type(e).__name__)

    # H1: resume a signed pause_entries persisted before the restart, so the
    # entry path (which reads control.STATE.pause_entries in memory) refuses
    # new entries after a restart exactly as it did before it.
    _load_persisted_pause()

    # T13-32: record the day-0 balance snapshot once (idempotent).
    _record_day0_snapshot()

    # H6: start the spot WebSocket streams for the assets in scope. The resting
    # guard reads these ticks (max_age 1.5s); without them every guard spot is
    # stale and the guard degrades to feed_stale. Started after the instance
    # lock so only the owning process spawns the threads.
    try:
        import binance_feed as _bf
        _assets = ["BTC", "ETH", "SOL", "XRP", "DOGE"]
        _bf.start_ws_streams([f"{a}USDT" for a in _assets])
        log.info("Spot WebSocket streams started for %s", ",".join(_assets))
    except Exception as e:
        log.warning("Spot WS streams unavailable (%s) - guard spot will be stale", type(e).__name__)

    # J2/L4/S-7: start the Polymarket US WebSocket stream. Identical wiring in
    # dry and live (parity, AGENTS.md 11b a); only the adapter differs.
    _start_poly_stream(trader)

    # L6: authenticated prewarm is live-only; dry mode must not read balances.
    _prewarm_order_session(args.live)

    # M2: MemPalace parity — resume hint (advisory; local DB wins),
    # then announce this session as online.
    try:
        trader.on_mempalace_session_start()
    except Exception as e:
        log.warning("MemPalace session start failed: %s - continuing without continuity", type(e).__name__)

    # C1: localhost push bus for peer messages. Log-only handler — the
    # poly trader takes no commands; the logstream stays the audit trail.
    try:
        import agent_identity as _ai
        from agent_bus import BusReceiver, BusServer

        def _bus_log(env):
            log.info("BUS message id=%s from=%s type=%s topic=%s body=%.200s",
                     env.get("message_id", ""), env.get("from_agent", ""),
                     env.get("type", ""), env.get("topic", ""),
                     str(env.get("body")))

        _poly_bus = BusServer(BusReceiver(_ai.POLY_TRADER, _bus_log,
                                          bridge=_mp_bridge()))
        _poly_bus.start()
        log.info("Agent bus listening on 127.0.0.1:%s", _poly_bus.port)
    except Exception as e:
        log.warning("Agent bus unavailable (%s) - logstream poll remains the path", type(e).__name__)

    # R17: SIGTERM/SIGINT -> clean shutdown after the current cycle finishes.
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _request_stop)
        except (ValueError, OSError):
            pass  # not main thread / unsupported platform: KeyboardInterrupt still works
    # L6: logging moves off the trading thread — a QueueHandler hands records
    # to a listener thread running the original stdout/file handlers. Failures
    # here keep inline logging (better duplicated than lost).
    _log_listener = None
    try:
        _log_queue = queue.Queue()
        _queue_handler = logging.handlers.QueueHandler(_log_queue)
        _root_logger = logging.getLogger()
        _old_handlers = _root_logger.handlers[:]
        _root_logger.handlers = [_queue_handler]
        _log_listener = logging.handlers.QueueListener(_log_queue, *_old_handlers)
        _log_listener.start()
    except Exception as e:
        log.warning("QueueHandler setup failed (%s) - logging stays inline", type(e).__name__)
    guard_stop = threading.Event()
    guard_thread = None
    snapshot_stop = threading.Event()
    snapshot_thread = None
    try:
        if args.live:
            log.info("Starting Polymarket US live trader")
        else:
            log.info("Starting Polymarket US experimental dry trader; not live validation")
        if args.once:
            # A persisted pause also gates the single-shot path: no cycle
            # until the pause is lifted (or a stop signal arrives).
            if _pause_entries_active() and not _wait_for_resume(trader, args.interval):
                return
            trader.cycle()
            return
        if getattr(config, "POLY_RESTING_GUARD_ENABLED", True):
            guard_interval = float(getattr(config, "POLY_GUARD_INTERVAL_S", 1.0))

            def _guard_loop():
                while not guard_stop.wait(guard_interval):
                    trader.resting_guard.evaluate()

            guard_thread = threading.Thread(target=_guard_loop, name="resting-guard", daemon=True)
            guard_thread.start()
            log.info("Resting-order guard fast loop started (interval %.1fs)", guard_interval)

        # Shared-exposure snapshot heartbeat: keep this venue's row inside the
        # interlock's 5.0s freshness window so the peer's reservations stop
        # failing closed on a ~13-minute publish cadence.
        def _snapshot_loop():
            _snapshot_publish_loop(trader, snapshot_stop,
                                   _snapshot_publish_interval())

        snapshot_thread = threading.Thread(target=_snapshot_loop,
                                           name="exposure-snapshot",
                                           daemon=True)
        snapshot_thread.start()
        log.info("Shared-exposure snapshot heartbeat started (interval %.2fs)",
                 _snapshot_publish_interval())

        # J5: Start cached control state refresher thread (250ms interval)
        # Keeps pause_entries in memory so guard tick doesn't hit the database.
        def _pause_cache_refresh():
            interval = float(getattr(config, "POLY_PAUSE_CACHE_REFRESH_S", 0.25))
            while not trader._pause_cache_stop.wait(interval):
                try:
                    from local_db import get_local_db
                    db = get_local_db()
                    # Use PRAGMA data_version for cheap change detection
                    conn = db._get_conn()
                    with db._lock:
                        data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                    pause_state = db.get_control_state("pause_entries")
                    with trader._pause_cache_lock:
                        trader._pause_cache = {"paused": bool(pause_state and pause_state.get("paused")),
                                               "version": data_version}
                except Exception as e:
                    # Log but don't crash the refresher
                    log.warning("J5: pause cache refresh failed: %s", type(e).__name__)

        trader._pause_cache_thread = threading.Thread(target=_pause_cache_refresh,
                                                      name="pause-cache-refresh",
                                                      daemon=True)
        trader._pause_cache_thread.start()
        log.info("J5: pause_entries cache refresher started (interval %.3fs)",
                 float(getattr(config, "POLY_PAUSE_CACHE_REFRESH_S", 0.25)))

        cycle_failures = 0
        # Type=notify unit: init (state, lock, signals) is done; systemd may
        # now consider the service started and enforce WatchdogSec.
        systemd_notify("READY=1")
        # H1: a signed pause_entries persisted across the restart holds the
        # process here — no trading cycles until resume_entries is applied via
        # the control inbox. The resting-order guard above stays live.
        if _pause_entries_active():
            _wait_for_resume(trader, args.interval)
        while not _stop_requested:
            cycle_start = time.monotonic()
            try:
                trader.cycle()
                cycle_failures = 0
            except KeyboardInterrupt:
                log.info("Polymarket US paper trader stopped by user.")
                break
            except Exception as e:
                cycle_failures += 1
                # R17: back off exponentially on repeated failures so a venue
                # outage does not hammer the API at full cadence.
                backoff = min(args.interval * (2 ** (cycle_failures - 1)), 300)
                log.error("Cycle error (%d consecutive, backing off %.0fs): %s",
                          cycle_failures, backoff, type(e).__name__)
                _sleep_with_watchdog(backoff)
                continue
            # Hold the cadence: cycle work counts toward the interval instead
            # of being added to it (a 20s ladder call must not stretch cycles).
            elapsed = time.monotonic() - cycle_start
            _sleep_with_watchdog(max(0.0, args.interval - elapsed))
        if _stop_requested:
            log.info("Stop signal received — shutting down cleanly.")
    finally:
        # L5: stop the guard fast loop first (it can enqueue writer ops).
        guard_stop.set()
        if guard_thread is not None:
            guard_thread.join(timeout=2.0)
        # Stop the exposure heartbeat with the guard: no dangling publisher.
        if snapshot_thread is not None:
            snapshot_stop.set()
            snapshot_thread.join(timeout=2.0)
        # J5: stop the pause cache refresher
        if hasattr(trader, "_pause_cache_stop"):
            trader._pause_cache_stop.set()
        if hasattr(trader, "_pause_cache_thread") and trader._pause_cache_thread is not None:
            trader._pause_cache_thread.join(timeout=2.0)
            log.info("J5: pause_entries cache refresher stopped")
        # J2: stop Polymarket US private WebSocket stream
        try:
            import poly_us_stream as _pus
            _s = _pus.get_poly_stream()
            if _s is not None:
                _s.stop()
                log.info("Polymarket US stream stopped")
        except Exception as e:
            log.warning("Polymarket US stream stop failed: %s", type(e).__name__)
        # V2: live mode pulls venue resting orders before the slow teardown —
        # an unmanned maker order is naked exposure once this process is gone.
        try:
            trader.cancel_all_resting_orders(reason="shutdown")
        except Exception as e:
            log.warning("Shutdown order cancel failed (non-fatal): %s", type(e).__name__)
        # L6: drain deferred ledger/DB writes so nothing is lost on shutdown.
        try:
            trader.flush_ledger(timeout=5.0)
        except Exception as e:
            log.warning("Ledger flush on shutdown failed: %s", type(e).__name__)
        # M2: final operational checkpoint, then flush the bridge before
        # releasing the instance lock.
        try:
            trader.on_mempalace_session_end()
        except Exception as e:
            log.warning("MemPalace session end failed: %s", type(e).__name__)
        try:
            _b = _mp_bridge()
            if _b is not None:
                _b.stop(timeout=5.0)
        except Exception as e:
            log.warning("MemPalace bridge stop failed: %s", type(e).__name__)
        # L6: logging goes through a QueueHandler/listener above the trading
        # thread — stop it after the last log call so shutdown output stays.
        if _log_listener is not None:
            try:
                _log_listener.stop()
            except Exception:
                pass
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
                # Not unlinked: unlinking lets a waiter lock the old inode while
                # a newcomer creates and locks a fresh one — two bots, two locks.
            except OSError:
                pass


if __name__ == "__main__":
    main()
