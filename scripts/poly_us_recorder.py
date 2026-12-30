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
    except OSError as e:
        # GAP 2026-12-04: the roll branch used to swallow OSError with a
        # bare pass, which left a closed/stale handle cached in
        # self.files - every later write for this family then failed
        # while the heartbeat still reported health. Log the failure.
        log("ROLL_FAIL path=%s err=%r" % (path, e))
import threading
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
DELTA_LOG = "/tmp/opencode/collected/poly_us/book_deltas.jsonl"
DELTAS_ENABLED = os.environ.get("POLY_BOOK_DELTAS", "1") != "0"
MAX_SLUGS = 25
# REST discovery is a fallback for long-dated markets only. The 15m/1h updown
# family (the one that matters) is clock-derived, so this can be slow and the
# recorder still picks up every new window within a second of it opening.
# Polymarket US documents 25 requests/second per source IP (read 2026-12-05,
# predictefy.com/polymarket-us-api). A discovery scan is at most MAX_PAGES=10
# requests, so even back-to-back scans are 0.17 req/s - 0.7% of the limit. The
# counter in the heartbeat proves the measured rate rather than assuming it.
DISCOVER_INTERVAL = 300
SNAPSHOT_MIN_INTERVAL = 5
# The venue sends the FULL bids/offers arrays (poly_us_stream._on_market_data
# keeps every level); the recorder used to throw all but 3 away and, because
# the main loop slept DISCOVER_INTERVAL, wrote at most one snapshot per slug
# per minute. 0 = record every level the venue sent.
BOOK_LEVELS = int(os.environ.get("POLY_BOOK_LEVELS", "0") or 0)
SNAPSHOT_INTERVAL_S = float(
    os.environ.get("POLY_SNAPSHOT_INTERVAL_S", str(SNAPSHOT_MIN_INTERVAL)) or 5)
HEARTBEAT_INTERVAL_S = 60.0
CRYPTO_HINTS = ("btc", "eth", "xrp", "sol")
UPDOWN_TIER_ORDER = {"15m": 0, "1h": 1, "1d": 2, "other": 3}


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


_rest_calls = 0
_rest_times = []
# Duration of the last reconnect (restart window), reported by gap_fields.
# The market channel has no sequence numbers and no gap detection, so a
# websocket disconnect silently loses updates and this window is real lost
# evidence: it is reported, never filled in.
_last_restart_ms = 0


def note_rest():
    """Count REST calls and the calls in the last 60s (the DDoS guard)."""
    global _rest_calls
    _rest_calls += 1
    now = time.time()
    _rest_times.append(now)
    while _rest_times and now - _rest_times[0] > 60:
        _rest_times.pop(0)


def fetch_page(offset):
    url = "%s?closed=false&categories=crypto&limit=%d&offset=%d" % (
        MARKETS_URL, PAGE_LIMIT, offset,
    )
    note_rest()
    req = urllib.request.Request(
        url, headers={"User-Agent": "poly-us-recorder/1"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("markets") or []


def fetch_book(slug):
    """REST /book snapshot for one slug (the reconnect re-sync).

    Polymarket's market channel has no sequence numbers and no gap
    detection, so a websocket disconnect silently loses updates and the only
    safe recovery is a REST re-fetch of the full book BEFORE resubscribing.
    Same gateway base URL, timeout and error handling as discovery, and
    counted by note_rest() like every other call. One call per slug per
    reconnect (<= MAX_SLUGS), against the venue's /book limit.
    """
    note_rest()
    req = urllib.request.Request(
        "%s/%s/book" % (MARKETS_URL, slug),
        headers={"User-Agent": "poly-us-recorder/1"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("marketData") or payload


def apply_book(stream, slug, book):
    """Replace one slug's cached book state with the REST snapshot.

    The caches get_bbo()/get_orderbook() read, so the next snapshot row is
    the venue's own post-hole book written at a measured receive time.
    NOTHING is written for the hole window itself: a disconnect is a
    recorded gap, never an interpolation. _mark_message() is deliberately
    not called - this is a REST fetch, not a websocket message, so the
    dead-man-switch age must keep counting through the hole.
    """
    yes_bids = []
    for level in book.get("bids") or []:
        price = stream._amount_float(level.get("px"))
        size = stream._safe_float(level.get("qty"))
        if price is not None and size is not None:
            yes_bids.append(
                poly_us_stream.OrderBookLevel(price=price, size=size))
    yes_asks = []
    for level in book.get("offers") or []:
        price = stream._amount_float(level.get("px"))
        size = stream._safe_float(level.get("qty"))
        if price is not None and size is not None:
            yes_asks.append(
                poly_us_stream.OrderBookLevel(price=price, size=size))
    yes_bids.sort(key=lambda x: x.price, reverse=True)
    yes_asks.sort(key=lambda x: x.price)
    now = time.time()
    with stream._orderbook_lock:
        stream._orderbook[slug] = poly_us_stream.OrderBook(
            slug=slug,
            yes_bids=yes_bids,
            yes_asks=yes_asks,
            no_bids=[],
            no_asks=[],
            updated_at=now,
        )
    with stream._bbo_lock:
        stream._bbo[slug] = poly_us_stream.BBO(
            slug=slug,
            yes_bid=yes_bids[0].price if yes_bids else None,
            yes_ask=yes_asks[0].price if yes_asks else None,
            updated_at=now,
        )


def resync_book(stream, slugs):
    """Re-fetch the REST /book for every slug being resubscribed and apply
    each as a full replacement of that slug's recorded book state.

    Called before resubscribing after a restart, and nowhere else: this is
    the reconnect path, not a poller. Measured cost is one /book request
    per slug (<= MAX_SLUGS=25), logged as REST_SYNC so the measured rate
    sits beside the discovery counter in the heartbeat.
    """
    t0 = time.time()
    n = 0
    for slug in slugs:
        try:
            book = fetch_book(slug)
        except Exception as e:
            log("rest resync failed %s: %r" % (slug, e))
            continue
        if not book:
            log("rest resync empty %s" % slug)
            continue
        apply_book(stream, slug, book)
        n += 1
    rest_ms = int((time.time() - t0) * 1000)
    log("REST_SYNC slugs=%d rest_ms=%d" % (n, rest_ms))
    return n


UPDOWN_FAMILIES = (("cpc", "btc"), ("cpcsol", "sol"),
                   ("cpceth", "eth"), ("cpcxrp", "xrp"))


def clock_slugs(now=None, window_min=15, ahead=1):
    """The short-window updown slugs, derived from the clock.

    Measured from the recorded tape: the family is exactly
    <prefix>-<coin>-updown-<window>m-YYYY-MM-DD-HHMMz, so the active and next
    windows need no REST call at all. This is the family that matters for
    trading, and REST polling is where the 429s came from.
    """
    now = time.time() if now is None else now
    step = window_min * 60
    base = int(now // step) * step
    out = []
    for i in range(ahead + 1):
        t = time.gmtime(base + i * step)
        stamp = "%04d-%02d-%02d-%02d%02dz" % (
            t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min)
        for prefix, coin in UPDOWN_FAMILIES:
            out.append("%s-%s-updown-%dm-%s" % (prefix, coin, window_min, stamp))
    return out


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


_delta_fp = None
_delta_lock = threading.Lock()
_delta_sig = {}
_delta_bytes = 0
_deltas_written = 0
_delta_errors = 0


def write_book_delta(slug, yes_bids, yes_asks):
    """Write one row per CHANGED full-book push, from the websocket thread.

    The venue pushes the whole ladder on every `market_data` message and
    consecutive pushes differ by the delta, so writing the changed push is a
    sub-second delta record. An identical push carries no information and is
    skipped (the fingerprint is per slug). The active file is rotated by the
    same RECORDER_ROLL_MB / __roll__ / retention path as every other segment;
    the handle is closed before the rename so the rotated inode cannot keep
    receiving rows.
    """
    global _delta_fp, _delta_bytes, _deltas_written, _delta_errors
    try:
        sig = json.dumps([yes_bids, yes_asks], separators=(",", ":"))
        if _delta_sig.get(slug) == sig:
            return 0
        _delta_sig[slug] = sig
        row = ('{"ts":%.3f,"slug":%s,"yes_bids":%s,"yes_asks":%s}'
               % (time.time(), json.dumps(slug), json.dumps(yes_bids),
                  json.dumps(yes_asks)))
        with _delta_lock:
            if _delta_fp is None:
                # line buffered: a written row must be readable and survive a
                # crash, not sit in the interpreter's buffer (test caught it)
                import recorder_retention
                # a prior process killed mid-write leaves a file ending
                # without a newline; the first new row would glue onto it and
                # both would be lost silently
                recorder_retention.ensure_line_terminated(
                    DELTA_LOG, log=log)
                _delta_fp = open(DELTA_LOG, "a", encoding="utf-8", buffering=1)
            _delta_fp.write(row + "\n")
            _delta_bytes += len(row) + 1
            _deltas_written += 1
            if _delta_bytes >= ROLL_BYTES:
                _delta_fp.close()
                _delta_fp = None
                _delta_bytes = 0
                __roll__(DELTA_LOG)
        return 1
    except Exception as e:
        _delta_errors += 1
        log("delta write error: %r" % (e,))
        return 0


def write_snapshot(stream, slugs, last_snap):
    now = time.time()
    lines = []
    for slug in slugs:
        if now - last_snap.get(slug, 0.0) < SNAPSHOT_MIN_INTERVAL:
            continue
        bbo = stream.get_bbo(slug)
        if bbo is None or bbo.yes_bid is None:
            continue
        depth = stream.get_orderbook_depth(
            slug, levels=BOOK_LEVELS or 10 ** 6) or {}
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
        import recorder_retention
        recorder_retention.ensure_line_terminated(BOOK_LOG, log=log)
        with open(BOOK_LOG, "a", encoding="utf-8") as fp:
            fp.write("\n".join(lines) + "\n")
    return len(lines)


def gap_fields(last_snap, slugs, now, interval):
    """A book that stopped updating must be loud, not a short file.

    Reports how many tracked slugs have no snapshot for more than three
    snapshot intervals, and the oldest age. Rule (a) of the seamless-recording
    signal: every recorder reports its gap signal every heartbeat.
    """
    # A slug that has never snapshotted is MISSING, not ancient: the old
    # default 0.0 made the age equal to the epoch and reported a 56-year-old
    # book (caught live 2026-12-05). Missing is loud on its own and honest.
    ages = [now - last_snap[s] for s in slugs if s in last_snap]
    missing = sum(1 for s in slugs if s not in last_snap)
    stale = sum(1 for a in ages if a > 3 * interval)
    # max(0.0, ...) because write_snapshot's clock can be a hair ahead of the
    # loop's now, which printed "-0.0"
    return "snaps_missing=%d snaps_stale=%d max_snap_age_s=%.1f restart_ms=%d" % (
        missing, stale, max(0.0, max(ages)) if ages else 0.0, _last_restart_ms)


def rotate_tape(stream):
    """Rotate the PolyStream-owned trade tape (TRADE_LOG).

    PolyStream holds the tape fd open in append mode on its WS thread, so a
    bare __roll__ rename would keep appending to the renamed inode and the
    fresh active file would stay empty. Close, rotate and reopen all under
    the stream's own _trade_lock: releasing it before the rename would let a
    trade reopen the active file inside the window, pinning its fd to the
    rotated (later unlinked) inode and silently dropping every later trade.
    The lock is held for the close/rotate/reopen only. Retention compression is
    ASYNC (recorder_retention.retain_async, a worker thread): a synchronous
    ~10-30s compression of a multi-GB cold segment inside this lock stalled the
    recorder's loop and dropped evidence (AUDIT 11, Delta 2026-12-04). So the
    lock is released in milliseconds and the queued WS trades resume; the
    compression finishes off-thread and the next rotation's sweep picks up
    anything it missed. Uses the same RECORDER_ROLL_MB / __roll__ / retain path
    as the book files. Called from the 60s main loop, never from a trade write.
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
        import recorder_retention
        recorder_retention.ensure_line_terminated(TRADE_LOG, log=log)
        stream._trade_fp = open(TRADE_LOG, "a", encoding="utf-8")
    log("tape rotated bytes=%d" % size)


class RecordingStream(poly_us_stream.PolyStream):
    """PolyStream plus an evidence-plane write of every changed book push.

    The client is money-path and is not edited: this subclass only adds a
    write AFTER the client has processed the message, so its book state and
    callbacks are exactly the client's own. Duplicate pushes are skipped.
    """

    def _on_market_data(self, message):
        super()._on_market_data(message)
        if not DELTAS_ENABLED:
            return
        slug = (message.get("marketData") or {}).get("marketSlug")
        if not slug:
            return
        with self._orderbook_lock:
            ob = self._orderbook.get(slug)
        if ob is None:
            return
        write_book_delta(
            slug,
            [[lvl.price, lvl.size] for lvl in ob.yes_bids],
            [[lvl.price, lvl.size] for lvl in ob.yes_asks],
        )


def make_stream():
    """Build the stream from resolved credentials, or not at all.

    Zeta (2026-12-05): an unresolved key_id/secret_key used to pass through
    as "", and PolyStream then never connects while get_bbo() returns None
    (poly_us_stream.py:78, "graceful degradation") - the recorder would
    heart-beat connected=False forever and silently record nothing. Both
    loaders return "" when no source resolves, so the empty case is the only
    silent-None path in the chain and it stops here instead.
    """
    key_id = client._load_key_id()
    secret_key = client._load_secret_key()
    if not key_id or not secret_key:
        raise RuntimeError(
            "CREDENTIALS_UNAVAILABLE: polymarket key_id/secret_key unresolved "
            "(checked env, then ~/.secrets/bw/polymarket_api_key.json and "
            "polymarket_secret_key.json); refusing to run the recorder "
            "unauthenticated"
        )
    return RecordingStream(
        key_id=key_id,
        secret_key=secret_key,
        trade_log=TRADE_LOG,
    )


def main():
    global _last_restart_ms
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
    last_hb = 0.0
    last_discover = 0.0
    snaps = 0
    snap_errors = 0
    cycle = 0
    while True:
        # The book cadence is now its own clock: discover() is a network call
        # on a 60s cadence and used to BE the loop's sleep, so snapshots could
        # not be written more than once a minute.
        time.sleep(1 if cycle else 5)
        cycle += 1
        now = time.time()
        try:
            snaps += write_snapshot(
                stream, list(stream._tracked_slugs), last_snap)
        except Exception as e:
            snap_errors += 1
            log("snapshot error: %r" % (e,))
        if now - last_hb >= HEARTBEAT_INTERVAL_S:
            last_hb = now
            with stream._bbo_lock:
                nbbo = sum(
                    1 for b in stream._bbo.values() if b.yes_bid is not None
                )
            log(
                "hb connected=%s bbo_nonnull=%d trades=%d last_msg_age=%.0fs "
                "snaps=%d snap_errors=%d deltas=%d delta_errors=%d "
                "levels=%d rest=%d rest_per_min=%d %s"
                % (
                    stream.is_connected(),
                    nbbo,
                    stream.trades_written,
                    now - (stream.last_message_at or 0),
                    snaps,
                    snap_errors,
                    _deltas_written,
                    _delta_errors,
                    BOOK_LEVELS,
                    _rest_calls,
                    len(_rest_times),
                    gap_fields(last_snap, list(stream._tracked_slugs), now,
                               SNAPSHOT_INTERVAL_S),
                )
            )
            try:
                rotate_tape(stream)
            except Exception as e:
                log("tape rotate error: %r" % (e,))
        # Clock-derived windows: no REST, no 429, picked up on the same tick
        # the window opens.
        tracked_now = set(stream._tracked_slugs)
        for s_ in clock_slugs(now):
            if s_ in tracked_now:
                continue
            if len(tracked_now) >= MAX_SLUGS:
                break
            try:
                stream.track(s_)
                tracked_now.add(s_)
                # PolyStream derives its request id from int(time*1000); two
                # tracks in the same millisecond collide ("request id already
                # exists") and the second subscribe is silently lost. Space
                # them so each gets its own id.
                time.sleep(0.003)
                log("clock track %s" % s_)
            except Exception as e:
                log("clock track failed %s: %r" % (s_, e))
        if now - last_discover < DISCOVER_INTERVAL:
            continue
        last_discover = now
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
            # The hole starts here: no live book from this point until the
            # resubscribe lands. The market channel has no sequence numbers
            # and no gap detection, so the only safe recovery is a REST
            # /book re-fetch of every slug BEFORE resubscribing.
            hole_t0 = time.time()
            stream.stop()
            time.sleep(2)
            slugs = open_slugs[:MAX_SLUGS]
            new_stream = make_stream()
            n_sync = resync_book(new_stream, slugs)
            for s in slugs:
                new_stream.track(s)
                time.sleep(0.003)  # distinct request ids, see clock track
            new_stream.start()
            stream = new_stream
            restart_ms = int((time.time() - hole_t0) * 1000)
            _last_restart_ms = restart_ms
            log(
                "REST_RESYNC_GAP start_ms=%d end_ms=%d duration_ms=%d slugs=%d"
                % (int(hole_t0 * 1000), int(time.time() * 1000), restart_ms,
                   n_sync)
            )
            last_snap = {}
            log("restarted tracked=%d" % len(stream._tracked_slugs))
            log("tracked slugs: %s" % ",".join(sorted(stream._tracked_slugs)))
        else:
            for s in fresh[: MAX_SLUGS - len(tracked)]:
                stream.track(s)
                time.sleep(0.003)  # distinct request ids, see clock track
            slugs = list(stream._tracked_slugs)
            log("tracked +%d -> %d" % (len(slugs) - len(tracked), len(slugs)))


if __name__ == "__main__":
    main()
