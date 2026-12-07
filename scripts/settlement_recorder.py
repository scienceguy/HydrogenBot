#!/usr/bin/env python3
"""Record read-only KXBTC15M/KXETH15M quotes and their settlement index reads."""
import argparse
import errno
import fcntl
import json
import logging
import os
import re
import sys
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kalshi_client import KalshiClient
from kalshi_ws import KalshiWebSocket

OUT_DIR = Path("/tmp/opencode/collected/settlement")
# One (Kalshi series, CF Benchmarks index) tuple per captured coin, so every row
# pairs its quote with the index that series settles against: BTC -> BRTI,
# ETH -> ETHUSD_RTI. Row fields are identical for both coins.
SERIES_COINS = (
    ("KXBTC15M", "BRTI"),
    ("KXETH15M", "ETHUSD_RTI"),
)
INDEX_ID = "BRTI"
HEARTBEAT_S = 60.0
# A 1 Hz capture loop that does not tick on time is a capture hole: a run that
# stopped writing 50 min before its own deadline (measured: last row
# 2026-12-04T23:59:59Z, deadline self-exit 00:50Z) had NO signal at all.
STALL_S = 2.0
# The startup hole this process inherits from the previous one: the restart seam
# (systemd RestartSec + interpreter + REST discovery + ws connect) plus any
# in-run stall that preceded the exit. Loud from the first heartbeat.
STARTUP_GAP_S = 120.0
log = logging.getLogger(__name__)

# PRIMARY/STANDBY (kalshi_depth_recorder.py pattern, 35db102). Two processes
# against one flock: the standby keeps its websocket live and DISCARDS rows, so
# the tape can never contain a row from two writers; when the primary dies the
# standby takes the lock and starts writing. Without it, two writers on one
# settlement is exactly how 13 duplicate settlement rows landed on 2026-12-02
# (same ticker+close_ts+result written 3x within 1.65s, measured).
LOCK_PATH = os.path.join(str(OUT_DIR), ".recorder.lock")
_standby = False
_lock_fd = None
_promoted_ms = None

# Settled-market idempotency: a (ticker, close_ts) market settles exactly ONCE,
# so that pair is the write key. Seeded from the day's existing rows at startup
# and kept in-run, the key makes a repeated settlement write a no-op instead of
# a dedupe pass afterwards.
_settled_keys = set()
_dup_skips = 0
_quotes = 0
_settlements = 0
_trade_rows = 0
_write_fails = 0
_seed_fails = 0
_last_write_ms = 0
_gaps = 0
_gap_max_ms = 0
_last_loop_tick = 0.0
_heartbeat_started = False


def settlement_key(row):
    """(ticker, close_ts): the market identity a settlement is unique per."""
    return "%s|%s" % (row.get("ticker"), row.get("close_ts"))


def try_primary():
    """Take the writer lock, or None if another recorder already holds it.

    flock is released by the kernel when the process dies, so a killed
    primary cannot leave a stale lock behind.
    """
    global _lock_fd
    try:
        os.makedirs(str(OUT_DIR), exist_ok=True)
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        log.warning("LOCK_OPEN_FAIL %r", exc)
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    _lock_fd = fd
    return fd


def promote_if_primary(recv_ms):
    """Standby -> primary when the lock is free. ~100ms throttle: the check is
    a non-blocking flock and there is no reason to attempt it per row."""
    global _standby, _promoted_ms
    if not _standby or recv_ms - (_promoted_ms or 0) < 100:
        return False
    if try_primary() is None:
        return False
    _standby = False
    _promoted_ms = recv_ms
    log.info("PROMOTED standby->primary pid=%d", os.getpid())
    return True


def seed_settled_keys(now=None):
    """Already-settled markets from today's tape: what a restart must not
    rewrite. Read-only, best effort, never fatal."""
    global _seed_fails
    now = time.time() if now is None else now
    path = _output_path(now)
    seeded = 0
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if '"settlement"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("record_type") == "settlement":
                    _settled_keys.add(settlement_key(row))
                    seeded += 1
    except OSError as exc:
        # Loud: a swallowed OSError here silently disables the duplicate gate,
        # which is the silent-empty failure class this recorder keeps hitting.
        _seed_fails += 1
        log.warning("SEED_FAIL path=%s errno=%r err=%r", path, exc.errno, exc)
        return 0
    return seeded


def note_last_row_ts(now=None):
    """recv_ts of the tape's last row, or None. The restart/gap signal reads
    the FILE, not memory: the previous process's rows are the only evidence of
    the hole this process inherited."""
    now = time.time() if now is None else now
    try:
        with _output_path(now).open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - (1 << 20)))
            tail = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            return float(json.loads(line).get("recv_ts"))
        except (ValueError, TypeError):
            continue
    return None


def note_gap(hole_ms):
    """Count one capture hole and keep the worst. Loud in the heartbeat and in
    the log, so the 165.5-minute class of hole cannot stay invisible."""
    global _gaps, _gap_max_ms
    if hole_ms <= 0:
        return
    _gaps += 1
    _gap_max_ms = max(_gap_max_ms, hole_ms)
    log.warning("GAP_END ms=%d", hole_ms)


def heartbeat_fields():
    """One heartbeat line, pure: the row-age signal is testable without
    running the capture loop (kalshi_depth_recorder.py pattern)."""
    age_s = ((time.time() * 1000.0 - _last_write_ms) / 1000.0
             if _last_write_ms else -1.0)
    return ("HEARTBEAT mode=%s quotes=%d settlements=%d trades=%d gaps=%d "
            "gap_max_ms=%d row_age_s=%.1f write_fails=%d dup_skips=%d "
            "seed_fails=%d"
            % ("standby" if _standby else "primary", _quotes, _settlements,
               _trade_rows, _gaps, _gap_max_ms, age_s, _write_fails,
               _dup_skips, _seed_fails))


def _heartbeat_loop():
    while True:
        time.sleep(HEARTBEAT_S)
        try:
            log.warning(heartbeat_fields())
        except Exception:  # the heartbeat itself must never die
            pass


def start_heartbeat():
    """One daemon thread per process; the capture loop never waits on it."""
    global _heartbeat_started
    if _heartbeat_started:
        return
    _heartbeat_started = True
    threading.Thread(target=_heartbeat_loop, name="settlement-heartbeat",
                     daemon=True).start()


def _close_ts(market):
    value = market.get("close_time")
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _active_markets(client, now):
    active = []
    for series, _index_id in SERIES_COINS:
        markets = client.get_markets(series_ticker=series, status="open",
                                     limit=100)
        for market in markets:
            close_ts = _close_ts(market)
            if market.get("ticker") and close_ts is not None and \
                    0 <= close_ts - now <= 15.5 * 60:
                active.append(market)
    return active


def _index_id_for(ticker):
    """The settlement index a ticker settles against; BTC keeps BRTI."""
    for series, index_id in SERIES_COINS:
        if ticker.startswith(series):
            return index_id
    return INDEX_ID


def make_row(ws, market, recv_ts=None):
    """Build one row without substituting values that never arrived."""
    ticker = market["ticker"]
    quote = ws.get_ticker(ticker)
    index_id = _index_id_for(ticker)
    brti_value, brti_age = ws.get_cfb_with_age(index_id)
    averages = ws.get_cfb_averages(index_id)
    no_bid = quote.no_bid if quote else None
    no_ask = quote.no_ask if quote else None
    # Match trader.py: Kalshi ticker frames carry YES; NO is its exact complement.
    if quote and no_bid is None and quote.yes_ask is not None:
        no_bid = round(1.0 - float(quote.yes_ask), 4)
    if quote and no_ask is None and quote.yes_bid is not None:
        no_ask = round(1.0 - float(quote.yes_bid), 4)
    return {
        "recv_ts": time.time() if recv_ts is None else recv_ts,
        "record_type": "settlement" if market.get("result") else "quote",
        "ticker": ticker,
        "close_ts": _close_ts(market),
        "yes_bid": quote.yes_bid if quote else None,
        "yes_ask": quote.yes_ask if quote else None,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "brti_value": brti_value,
        "brti_age": brti_age,
        "avg_60s_data": averages.get("avg_60s_data"),
        "last_60s_windowed_average_15min": averages.get(
            "last_60s_windowed_average_15min"),
        "result": market.get("result") or None,
        "expiration_value": market.get("expiration_value"),
    }


def record_settlement(ticker, market, official, ws):
    """One settlement write with its accounting. Returns True only when the
    row is on disk.

    Review defect 1 (2026-12-05): the poll used to call append_row() and then
    unconditionally ran rows += 1, settled.add(ticker) and
    log.info("Settlement recorded"). A standby discard or an ENOSPC write
    failure therefore marked the ticker settled, and a ticker marked settled is
    never written by the promoted primary - a permanent, invisible loss.
    """
    global _settlements
    if append_row(_output_path(time.time()),
                  make_row(ws, {**market, **official})):
        _settlements += 1
        _settled_keys.add(settlement_key({**market, **official}))
        log.info("Settlement recorded for %s", ticker)
        return True
    log.warning("SETTLEMENT_WRITE_FAILED ticker=%s state=%s", ticker,
                "standby" if _standby else "primary")
    return False


def _trade_number(msg, keys):
    """First parseable numeric field; yes_price is cents, the rest as-is."""
    for key, scale in keys:
        value = msg.get(key)
        if value is None:
            continue
        try:
            return round(float(value) * scale, 6)
        except (TypeError, ValueError):
            continue
    return None


def _on_trade(msg):
    """Append one real venue trade print; unparseable prices are marked, never fatal."""
    price = _trade_number(msg, (
        ("price", 1.0), ("yes_price_dollars", 1.0), ("px", 1.0),
        ("yes_price", 0.01),
    ))
    size = _trade_number(msg, (("size", 1.0), ("count", 1.0), ("count_fp", 1.0)))
    try:
        row = {
            "recv_ts": time.time(),
            "record_type": "trade",
            "ticker": msg.get("market_ticker") or msg.get("ticker"),
            "trade_id": msg.get("trade_id") or msg.get("id"),
            "price": price,
            "size": size,
            "side": msg.get("side") or msg.get("taker_side"),
            "ts": msg.get("ts") or msg.get("timestamp"),
        }
        if price is None:
            row["parse_error"] = "price"
        append_row(_output_path(time.time()), row)
    except Exception as exc:
        log.warning("trade row write failed: %s", exc)


ROLL_BYTES = int(os.environ.get("SETTLEMENT_ROLL_MB", "200")) * 1024 * 1024
ROLL_CHECK_S = 5.0
_last_roll_check = 0.0
# CLOSED-DAY RETIREMENT (Delta, 2026-12-05). OUT_DIR names the ACTIVE file by UTC
# date (_output_path), so every closed day is the active file of a
# never-again-rotated family: family_segments() is prefix-scoped and retain()
# never touches the active file, i.e. one raw day-file per day, forever
# (2026-12-02 is 1.07 GiB raw in one day, written before the roll hook landed).
# The retirement below reaches that hole with recorder_retention's own
# mechanisms only; set SETTLEMENT_KEEP_DAYS=0 to disable the day-level prune.
SETTLEMENT_KEEP_DAYS = int(os.environ.get("SETTLEMENT_KEEP_DAYS", "14"))
DAY_RETIRE_MTIME_S = 60.0
DAY_NAME_RE = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl")
DAY_SEGMENT_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl\.(\d+)(\.zst)?")
_retire_guard = threading.Lock()
_retire_running = False


def _roll_and_retain(path):
    """Rotate at the cap and hand the cold segment to retention - the depth
    recorder's proven pattern (485f464): a full disk must never kill the
    settlement tape, and the tape must not grow unbounded (Gamma measured
    1.90 GB/day with no roll, an ENOSPC in ~5.7 days at the 2026-12-04 rate)."""
    try:
        if os.path.getsize(path) < ROLL_BYTES:
            return
        for i in range(5, 0, -1):
            src, dst = "%s.%d" % (path, i), "%s.%d" % (path, i + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(str(path), str(path) + ".1")
        import recorder_retention
        recorder_retention.retain_async(str(path), log=lambda m: log.warning(m))
    except OSError as exc:
        # Loud, never fatal: the row is already on disk and the tape survives.
        log.warning("SETTLEMENT_ROLL_FAIL path=%s err=%r", path, exc)


def append_row(path, row):
    """Append one row; True only when the row is on disk. Three write gates:
    a standby discards (two writers cannot duplicate a row), an already-written
    settlement key is skipped (a market settles once), and a write failure is
    counted and logged, never swallowed into a silent capture hole."""
    global _settlements, _quotes, _trade_rows, _write_fails, _last_write_ms
    global _last_roll_check, _dup_skips
    if _standby:
        return False  # discard: the primary owns the file
    kind = row.get("record_type")
    if kind == "settlement":
        key = settlement_key(row)
        if key in _settled_keys:
            _dup_skips += 1
            log.warning("SETTLEMENT_DUP_SKIPPED key=%s", key)
            return False
        _settled_keys.add(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A prior process killed mid-write leaves this file ending without a
        # newline; appending would glue the first new row onto it and lose
        # both silently (measured: the kalshi book .0.zst generation ends
        # mid-JSON for exactly this reason).
        import recorder_retention
        recorder_retention.ensure_line_terminated(str(path), log=log.warning)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError as exc:
        _write_fails += 1
        log.warning("WRITE_FAIL path=%s err=%r", path, exc)
        if exc.errno == errno.ENOSPC:
            # ENOSPC can leave the 0-byte segment the append opened behind,
            # which retention would later compress as if it were evidence.
            try:
                if os.path.getsize(path) == 0:
                    os.unlink(path)
            except OSError:
                pass
        return False
    _last_write_ms = time.time() * 1000.0
    if kind == "settlement":
        _settlements += 1
    elif kind == "trade":
        _trade_rows += 1
    else:
        _quotes += 1
    now = time.time()
    if now - _last_roll_check >= ROLL_CHECK_S:
        _last_roll_check = now
        _roll_and_retain(path)
        _retire_closed_days_async(now)
    return True


def _retire_closed_days_async(now):
    """Retire closed UTC days on ONE background thread: the 1 Hz capture loop
    must never wait on a whole-day compression. The one-pass guard mirrors
    recorder_retention.py's _RETAIN_RUNNING, so overlapping calls collapse; a
    skipped call is not a loss because every later pass lists the directory
    again. Loud, never fatal."""
    global _retire_running
    with _retire_guard:
        if _retire_running:
            return
        _retire_running = True

    def _work():
        global _retire_running
        try:
            _retire_closed_days(now)
        except Exception as exc:  # a dying thread must never fail silently
            log.warning("SETTLEMENT_DAY_RETIRE_FAIL err=%r", exc)
        finally:
            _retire_running = False

    try:
        threading.Thread(target=_work, name="settlement-day-retire",
                         daemon=True).start()
    except Exception as exc:
        _retire_running = False
        log.warning("SETTLEMENT_DAY_RETIRE_SPAWN_FAIL err=%r", exc)


def _retire_closed_days(now):
    """Compress, adopt and keep-bound every CLOSED UTC day, then prune days
    beyond SETTLEMENT_KEEP_DAYS. Today's file is the active one and is never
    retired here; intra-day rolling stays with _roll_and_retain."""
    import recorder_retention

    today = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    try:
        names = os.listdir(OUT_DIR)
    except OSError as exc:
        log.warning("SETTLEMENT_DAY_LIST_FAIL dir=%s err=%r", OUT_DIR, exc)
        return
    pinned = recorder_retention.read_locks()
    for name in sorted(names):
        if not DAY_NAME_RE.fullmatch(name) or name == today + ".jsonl":
            continue
        raw = os.path.join(OUT_DIR, name)
        try:
            mtime = os.path.getmtime(raw)
        except OSError:
            continue
        # 60s guard: a UTC-midnight boundary row may still open yesterday's
        # path, and compressing would delete an inode that still has a writer.
        if now - mtime < DAY_RETIRE_MTIME_S:
            continue
        if os.path.abspath(raw) in pinned:
            log.warning("SETTLEMENT_DAY_PINNED path=%s", raw)
            continue
        try:
            if not recorder_retention.compress_segment(
                    raw, log=lambda m: log.warning(m)):
                continue  # verify failed: the raw day file is the honest record
            recorder_retention.adopt_orphan_zst(raw)
            recorder_retention.retain_async(raw, log=lambda m: log.warning(m))
        except Exception as exc:  # one hostile day never aborts the pass
            log.warning("SETTLEMENT_DAY_RETIRE_FAIL path=%s err=%r", raw, exc)
            continue
        log.info("SETTLEMENT_DAY_RETIRED path=%s", raw)
    _prune_closed_days(today, pinned)


def _prune_closed_days(today, pinned):
    """Day-level keep: delete a closed day's COMPRESSED segments once the day is
    older than SETTLEMENT_KEEP_DAYS. One level up from family_segments() is
    unavoidable - that helper is prefix-scoped and cannot count across date
    families. keep<=0 disables pruning (recorder_retention.py's own keep<=0
    early return), so KEEP_DAYS=0 keeps every closed day compressed forever.
    Only .zst archives are deleted; a raw day file is never pruned, so an
    unverified or unpinned day always survives this pass."""
    keep = SETTLEMENT_KEEP_DAYS
    if keep <= 0:
        return
    try:
        cutoff = date.fromisoformat(today) - timedelta(days=keep)
    except ValueError:
        return
    try:
        names = os.listdir(OUT_DIR)
    except OSError:
        return
    for name in names:
        match = DAY_SEGMENT_RE.fullmatch(name)
        if not match or not match.group(3):
            continue
        try:
            day = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if day >= cutoff:
            continue
        path = os.path.join(OUT_DIR, name)
        if os.path.abspath(path) in pinned:
            log.warning("SETTLEMENT_DAY_PRUNE_PINNED path=%s", path)
            continue
        try:
            os.unlink(path)
        except OSError as exc:
            log.warning("SETTLEMENT_DAY_PRUNE_FAIL path=%s err=%r", path, exc)
            continue
        log.info("SETTLEMENT_DAY_PRUNED path=%s", path)


def _output_path(now):
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    return OUT_DIR / (day + ".jsonl")


def contested_summary(asks):
    values = [float(ask) for ask in asks if ask is not None]
    return {
        "yes_ask_min": min(values) if values else None,
        "yes_ask_max": max(values) if values else None,
        "seconds_5c_95c": sum(0.05 <= ask <= 0.95 for ask in values),
    }


def sample_cfb_averages(ws, seen_windows):
    """One CF Benchmarks average row per distinct 60-second window, per index.

    WHY (research round 4, 2026-12-05): KXBTC15M/KXBTCD settle on the venue's
    own simple 60-second BRTI average (docs.kalshi.com/websockets/
    cfbenchmarks-value: the per-second channel "includes averages"; the 5 Hz
    channel is lean and has none). We already capture that average on every
    quote row, but quotes are written on a 15-30s discovery cadence, so the
    window that actually spans a market's cutoff is often missing from the
    tape. Measured: on 231 settled rows our poll-time average differs from the
    venue's expiration_value by a mean of $7.34 (0.012% of the index), which is
    poll timing, not capture error. Sampling every second and writing only when
    the window advances puts the cutoff window in the tape for every market.

    Returns the number of rows written. Never raises: a missing or malformed
    average is skipped, not fabricated.
    """
    written = 0
    for _series, index_id in SERIES_COINS:
        try:
            avgs = ws.get_cfb_averages(index_id) or {}
        except Exception as exc:
            log.warning("CFB_SAMPLE_FAIL index=%s err=%r", index_id, exc)
            continue
        avg60 = avgs.get("avg_60s_data")
        if not isinstance(avg60, dict) or avg60.get("value") is None:
            continue
        key = (index_id, avg60.get("window_end_ts_exclusive"))
        if key in seen_windows:
            continue
        seen_windows.add(key)
        row = {
            "recv_ts": time.time(),
            "record_type": "cfb_average",
            "index_id": index_id,
            "avg_60s_data": avg60,
            "last_60s_windowed_average_15min":
                avgs.get("last_60s_windowed_average_15min"),
        }
        if append_row(_output_path(row["recv_ts"]), row):
            written += 1
    return written


def record(client, ws, minutes=20.0, once=False, startup_seconds=10.0):
    global _standby, _last_loop_tick
    started = time.time()
    # PRIMARY/STANDBY (kalshi_depth_recorder.py, 35db102): one writer at a
    # time. A standby keeps this websocket live and discards rows, so two
    # processes can never write the same settlement twice; when the primary
    # dies the standby promotes on the next tick instead of waiting for
    # systemd's RestartSec.
    if try_primary() is None:
        _standby = True
        log.warning("STANDBY another recorder holds the lock pid=%d",
                    os.getpid())
    else:
        log.info("PRIMARY lock acquired pid=%d", os.getpid())
    seed_settled_keys(started)
    # The hole this process inherits, read from the tape's last row rather
    # than memory: the restart seam plus any stall the previous run died
    # with. Loud here and in every heartbeat, never silent.
    last_ts = note_last_row_ts(started)
    if last_ts is not None:
        hole_ms = int((started - last_ts) * 1000.0)
        if hole_ms > STARTUP_GAP_S * 1000.0:
            note_gap(hole_ms)
            log.warning("GAP_INHERITED ms=%d", hole_ms)
    start_heartbeat()
    markets = {m["ticker"]: m for m in _active_markets(client, time.time())}
    ws.subscribe_ticker(list(markets))
    ws.subscribe_trade(list(markets))
    ws.set_trade_callback(_on_trade)
    log.info("Ticker subscription sent for active markets: %s", sorted(markets))
    ws.subscribe_cfb_value([index_id for _, index_id in SERIES_COINS])
    ws.subscribe_cfb_value_5hz([index_id for _, index_id in SERIES_COINS])
    ws.start()
    deadline = time.time() + minutes * 60
    next_discovery = time.time() + 30
    next_settlement_poll = time.time() + 15
    # one row per distinct 60s window per index: the settlement quantity
    next_cfb_sample = 0.0
    seen_cfb_windows = set()
    final_minute_ts = defaultdict(list)
    final_minute_asks = defaultdict(list)
    summarized = set()
    settled = set()
    rows = 0
    try:
        if once:
            end = time.time() + startup_seconds
            while time.time() < end and ws.get_cfb_value(INDEX_ID) is None:
                time.sleep(0.1)
        while once or time.time() < deadline:
            now = time.time()
            # A 1 Hz loop that does not tick on time is a capture hole: the
            # stall that preceded a deadline self-exit had no signal at all.
            if _last_loop_tick and now - _last_loop_tick > STALL_S:
                note_gap(int((now - _last_loop_tick) * 1000.0))
            _last_loop_tick = now
            promote_if_primary(time.time() * 1000.0)
            if not once and now >= next_discovery:
                try:
                    fresh = _active_markets(client, now)
                    new = [m["ticker"] for m in fresh if m["ticker"] not in markets]
                    markets.update({m["ticker"]: m for m in fresh})
                    if new:
                        ws.subscribe_ticker(new)
                        ws.subscribe_trade(new)
                        log.info("Ticker subscription sent for new active window: %s", new)
                except Exception as exc:
                    log.error("Market discovery failed: %s", exc)
                next_discovery = now + 30

            for ticker, market in list(markets.items()):
                close_ts = market.get("close_ts") or _close_ts(market)
                if ticker in settled or (close_ts is not None and now > close_ts):
                    continue
                row = make_row(ws, market, recv_ts=now)
                if append_row(_output_path(now), row):
                    # only a row that is actually on disk is a recorded quote
                    rows += 1
                if close_ts is not None and close_ts - 60 <= now <= close_ts:
                    final_minute_ts[ticker].append(now)
                    final_minute_asks[ticker].append(row["yes_ask"])
            if now >= next_cfb_sample:
                next_cfb_sample = now + 1.0
                if sample_cfb_averages(ws, seen_cfb_windows):
                    _last_write_ms = time.time() * 1000.0

            if once:
                break

            for ticker, stamps in final_minute_ts.items():
                close_ts = _close_ts(markets[ticker])
                if ticker not in summarized and close_ts is not None and now > close_ts:
                    stats = contested_summary(final_minute_asks[ticker])
                    log.info(
                        "Final minute %s: yes_ask_min=%s yes_ask_max=%s "
                        "seconds_5c_95c=%d rows=%d",
                        ticker, stats["yes_ask_min"], stats["yes_ask_max"],
                        stats["seconds_5c_95c"], len(stamps),
                    )
                    summarized.add(ticker)

            if now >= next_settlement_poll:
                for ticker, market in markets.items():
                    close_ts = _close_ts(market)
                    if ticker in settled or close_ts is None or now < close_ts + 5:
                        continue
                    try:
                        official = client.get_market(ticker, timeout=10)
                        if official.get("result") and record_settlement(
                                ticker, market, official, ws):
                            rows += 1
                    except Exception as exc:
                        log.error("Settlement fetch failed for %s: %s", ticker, exc)
                next_settlement_poll = now + 15
            time.sleep(max(0.0, 1.0 - (time.time() - now)))
    finally:
        ws.stop()
    return {"rows": rows, "markets": len(markets), "settled": len(settled),
            "final_minute_rows": sum(map(len, final_minute_ts.values()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=20.0)
    parser.add_argument("--once", action="store_true",
                        help="Wait briefly for the feed, then write one snapshot")
    parser.add_argument("--startup-seconds", type=float, default=10.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stats = record(KalshiClient(), KalshiWebSocket(), minutes=args.minutes,
                   once=args.once, startup_seconds=args.startup_seconds)
    print(json.dumps(stats, sort_keys=True))


if __name__ == "__main__":
    main()
