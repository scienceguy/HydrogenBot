# EVIDENCE-PLANE RECORDER OF RECORD - Polymarket US trades + BBO/ladder.
#
# This tracked file is the version of record: it is reviewed, gated and
# versioned. The long-running capture launches from
# /tmp/opencode/poly_us_recorder.py, which is now a delegation shim that
# runpy-executes this file (same PID, argv, env; the wrapper sets
# cwd=/tmp/opencode/HydrogenBot and PYTHONPATH=/tmp/opencode/HydrogenBot).
# The retention hook inside __roll__ (import recorder_retention /
# recorder_retention.retain(path)) is part of the recorded behaviour as of
# de76f6d. Tape rotation (rotate_tape) was added 2026-12-04: the trade tape
# had no rotation at all before that.
"""Continuous Polymarket US recorder: trades + BBO/ladder snapshots.

Read-only market data. Every 60s re-discovers open crypto markets via the
public gateway list (one discovery pass/cycle of <=10 page requests, well
under the 20 req/s/IP limit) and keeps up to 25 slugs tracked on PolyStream,
preferring short-window updown markets (15m > 1h > 1d). Trades go to
POLY_US_TRADE_LOG;
BBO + top-3 ladder snapshots go to book_continuous.jsonl (max 1 per slug
per 5s, flushed). PolyStream has no untrack, so a diverging open-market set
is handled by a stream restart (also clears the per-connection sub cap).
"""
import json
import os

ROLL_BYTES = int(os.environ.get('RECORDER_ROLL_MB', '400')) * 1024 * 1024

def __roll__(path: str) -> None:
    """Rotate at the configured cap: path -> path.1, so a full disk never
    kills the recorder again (reviewer condition C3 / 2026-12-03 ENOSPC)."""
    try:
        if os.path.getsize(path) >= ROLL_BYTES:
            for i in range(5, 0, -1):
                src, dst = f"{path}.{i}", f"{path}.{i + 1}"
                if os.path.exists(src):
                    os.replace(src, dst)
            os.replace(path, path + ".1")
            # AUDIT 11 (Delta, 2026-12-04): off the event loop. retain_async
            # touches only the COLD path.1 whose handle was closed above, so
            # the active file never waits for a compression.
            import recorder_retention
            recorder_retention.retain_async(path, log=log)
    except OSError:
        pass
import time
import urllib.request

import poly_us_stream
import polymarket_us_client as client

MARKETS_URL = "https://gateway.polymarket.us/v1/markets"
PAGE_LIMIT = 500
MAX_PAGES = 10
PAGE_PAUSE = 0.25
TRADE_LOG = "/tmp/opencode/collected/poly_us/tape_continuous_trades.jsonl"
BOOK_LOG = "/tmp/opencode/collected/poly_us/book_continuous.jsonl"
MAX_SLUGS = 25
DISCOVER_INTERVAL = 60
SNAPSHOT_MIN_INTERVAL = 5
CRYPTO_HINTS = ("btc", "eth", "xrp", "sol")
UPDOWN_TIER_ORDER = {"15m": 0, "1h": 1, "1d": 2, "other": 3}


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


def fetch_page(offset):
    url = "%s?closed=false&categories=crypto&limit=%d&offset=%d" % (
        MARKETS_URL, PAGE_LIMIT, offset,
    )
    req = urllib.request.Request(
        url, headers={"User-Agent": "poly-us-recorder/1"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("markets") or []


def discover_slugs():
    """Page through every open crypto market (up to MAX_PAGES pages of
    PAGE_LIMIT). The short-window updown family sits beyond page 1, so a
    single-page fetch silently lost it; a full scan per cycle means any
    open market that shifts pages as windows roll is still collected."""
    updown, crypto, other, seen = [], [], [], set()
    n_seen = 0
    for page in range(MAX_PAGES):
        markets = fetch_page(page * PAGE_LIMIT)
        n_seen += len(markets)
        for m in markets:
            slug = m.get("slug")
            if not slug or slug in seen or m.get("closed") or not m.get("active", True):
                continue
            seen.add(slug)
            low = slug.lower()
            if "updown" in low and any(a in low for a in CRYPTO_HINTS):
                tier = "other"
                for t in ("15m", "1h", "1d"):
                    if "-%s-" % t in low:
                        tier = t
                        break
                updown.append(
                    (UPDOWN_TIER_ORDER.get(tier, 3), m.get("endDate") or "", slug)
                )
            elif any(a in low for a in CRYPTO_HINTS):
                crypto.append(slug)
            else:
                other.append(slug)
        if len(markets) < PAGE_LIMIT:
            break
        time.sleep(PAGE_PAUSE)
    updown.sort()
    slugs = [s for _, _, s in updown][:MAX_SLUGS]
    if len(slugs) < MAX_SLUGS:
        slugs += (crypto + other)[: MAX_SLUGS - len(slugs)]
    return slugs, n_seen


def write_snapshot(stream, slugs, last_snap):
    now = time.time()
    lines = []
    for slug in slugs:
        if now - last_snap.get(slug, 0.0) < SNAPSHOT_MIN_INTERVAL:
            continue
        bbo = stream.get_bbo(slug)
        if bbo is None or bbo.yes_bid is None:
            continue
        depth = stream.get_orderbook_depth(slug, levels=3) or {}
        lines.append(
            json.dumps(
                {
                    "ts": now,
                    "slug": slug,
                    "bestBid": bbo.yes_bid,
                    "bestAsk": bbo.yes_ask,
                    "ladder": depth,
                },
                separators=(",", ":"),
            )
        )
        last_snap[slug] = now
    if lines:
        __roll__(BOOK_LOG)
        with open(BOOK_LOG, "a", encoding="utf-8") as fp:
            fp.write("\n".join(lines) + "\n")


def rotate_tape(stream):
    """Rotate the PolyStream-owned trade tape (TRADE_LOG).

    PolyStream holds the tape fd open in append mode on its WS thread, so a
    bare __roll__ rename would keep appending to the renamed inode and the
    fresh active file would stay empty. Close, rotate and reopen all under
    the stream's own _trade_lock: releasing it before the rename would let a
    trade reopen the active file inside the window, pinning its fd to the
    rotated (later unlinked) inode and silently dropping every later trade.
    The lock is held for the whole rotation including retention compression
    (~10-20s once per ROLL_BYTES); queued WS trades are processed after it,
    so the cost is a bounded coverage gap, never silent loss. Uses the same
    RECORDER_ROLL_MB / __roll__ / retain path as the book files. Called from
    the 60s main loop, never from a trade write.
    """
    with stream._trade_lock:
        fp = stream._trade_fp
        if fp is None:
            return
        try:
            size = os.path.getsize(TRADE_LOG)
        except OSError:
            return
        if size < ROLL_BYTES:
            return
        fp.close()
        stream._trade_fp = None
        __roll__(TRADE_LOG)
        # same encoding as poly_us_stream._on_trade's lazy open
        stream._trade_fp = open(TRADE_LOG, "a", encoding="utf-8")
    log("tape rotated bytes=%d" % size)


def make_stream():
    return poly_us_stream.PolyStream(
        key_id=client._load_key_id(),
        secret_key=client._load_secret_key(),
        trade_log=TRADE_LOG,
    )


def main():
    os.makedirs(os.path.dirname(TRADE_LOG), exist_ok=True)
    slugs, n_markets = discover_slugs()
    stream = make_stream()
    # Track before start(): only the batch resubscribe at connect fires,
    # avoiding per-slug subscribe requests that duplicate it and blow the
    # per-connection subscription cap.
    for s in slugs:
        stream.track(s)
    stream.start()
    log("start markets=%d tracked=%d" % (n_markets, len(stream._tracked_slugs)))
    log("tracked slugs: %s" % ",".join(sorted(stream._tracked_slugs)))

    last_snap = {}
    cycle = 0
    while True:
        time.sleep(5 if cycle == 0 else DISCOVER_INTERVAL)
        cycle += 1
        # Heartbeat + snapshot first: a discover failure must not block
        # book recording.
        with stream._bbo_lock:
            nbbo = sum(
                1 for b in stream._bbo.values() if b.yes_bid is not None
            )
        log(
            "hb connected=%s bbo_nonnull=%d trades=%d last_msg_age=%.0fs"
            % (
                stream.is_connected(),
                nbbo,
                stream.trades_written,
                time.time() - (stream.last_message_at or 0),
            )
        )
        try:
            write_snapshot(stream, list(stream._tracked_slugs), last_snap)
        except Exception as e:
            log("snapshot error: %r" % (e,))
        try:
            rotate_tape(stream)
        except Exception as e:
            log("tape rotate error: %r" % (e,))
        try:
            open_slugs, n_markets = discover_slugs()
        except Exception as e:
            log("discover failed: %r" % (e,))
            continue
        tracked = set(stream._tracked_slugs)
        fresh = [s for s in open_slugs if s not in tracked]
        stale = tracked - set(open_slugs)
        if not fresh and not stale:
            continue
        # No untrack in PolyStream: restart the stream to swap the tracked
        # set. Only restart when slugs actually went stale; new slugs are
        # tracked incrementally without a reconnect.
        if stale or len(tracked) + len(fresh) > MAX_SLUGS:
            log(
                "restart: stale=%d fresh=%d tracked=%d"
                % (len(stale), len(fresh), len(tracked))
            )
            stream.stop()
            time.sleep(2)
            stream = make_stream()
            slugs = open_slugs[:MAX_SLUGS]
            for s in slugs:
                stream.track(s)
            stream.start()
            last_snap = {}
            log("restarted tracked=%d" % len(stream._tracked_slugs))
            log("tracked slugs: %s" % ",".join(sorted(stream._tracked_slugs)))
        else:
            for s in fresh[: MAX_SLUGS - len(tracked)]:
                stream.track(s)
            slugs = list(stream._tracked_slugs)
            log("tracked +%d -> %d" % (len(slugs) - len(tracked), len(slugs)))


if __name__ == "__main__":
    main()
