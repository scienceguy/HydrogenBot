#!/usr/bin/env python3
# EVIDENCE-PLANE RECORDER OF RECORD - Kalshi depth/trade top-of-book capture.
#
# This tracked file is the version of record: it is reviewed, gated and
# versioned. The long-running capture that has produced this data since
# 2026-12-03 launches from /tmp/opencode/kalshi_depth_recorder.py, which is
# now a delegation shim that runpy-executes this file (same PID, argv, env;
# the wrapper sets cwd=/tmp/opencode/HydrogenBot and
# PYTHONPATH=/tmp/opencode/HydrogenBot). The retention hook inside __roll__
# (import recorder_retention / recorder_retention.retain(path)) is part of
# the recorded behaviour as of de76f6d, not an optional add-on.
"""Real Kalshi top-of-book SIZE capture via public WebSocket.

Subscribes to orderbook_delta + trade for open KXBTC15M/KXETH15M markets.
Maintains a local book from snapshot+deltas and appends per-update top-of-book
lines (with REAL sizes) to per-series jsonl files. Public data only, no auth,
no orders. Reconnects on seq gap, 60s silence, or every 5 min ticker refresh.
"""
import asyncio
import base64
import errno
import fcntl
import json
import os
import stat

import recorder_retention
import sys

ROLL_BYTES = int(os.environ.get('RECORDER_ROLL_MB', '400')) * 1024 * 1024
SIZE_CHECK_MS = 5000  # per-file window for the roll-cap size check
# Oldest top-of-book row that may describe a fill's mid. 10s keeps the
# attached mid inside the 1s/3s/10s markout horizons' own neighbourhood.
MARKOUT_BOOK_MAX_AGE_MS = 10000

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
        # GAP 2026-12-04: a roll failure must be loud. The bare pass here is
        # how a 4h22m capture gap stayed invisible while the heartbeat
        # reported health.
        log("ROLL_FAIL path=%s err=%r" % (path, e))
import time
import urllib.request

import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

BASE = "https://api.elections.kalshi.com/trade-api/v2"
WS_HOST = "external-api-ws.kalshi.com"
WS_URL = "wss://%s/trade-api/ws/v2" % WS_HOST
WS_PATH = "/trade-api/ws/v2"
KEY_PATH = os.path.expanduser("~/.secrets/kalshi_private.pem")


# AUDIT 6 (Delta, 2026-12-04): the recorder used to read KALSHI_KEY_ID only
# from the foregone tree (/opt/superbot/.env, a different repo whose four
# units are stopped), so removing that file silently downgraded the evidence
# plane to AUTH_UNAVAILABLE. Zeta (2026-12-05): that legacy fallback is now
# DROPPED - AGENTS.md forbids depending on the foregone tree, and the unit
# can never read the root-only /etc file. The replacement is the house
# Bitwarden mirror, verified to resolve the SAME key id (equality-checked
# against the old value, never printed) and, in kalshi_gpt_rsa_key.json,
# the very PEM used as KEY_PATH above. Resolution order: the unit's own
# environment, the mirror, then the operative /etc env file. A key value is
# never logged here or anywhere.
KEY_ID_MIRROR = os.path.expanduser("~/.secrets/bw/kalshi_gpt_api_key.json")
KEY_ID_ENV_FILE = "/etc/hydrogenbot/kalshi.env"


def _key_id_from_file(path):
    """First KALSHI_KEY_ID= in an env file; None when absent or unreadable
    (/etc/hydrogenbot/kalshi.env is root-only 640, so a user unit falls
    through to the next source)."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("KALSHI_KEY_ID="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        return None
    return None


def _key_id_from_mirror(path):
    """Key id from the ~/.secrets/bw mirror (same refusal rule as the venue
    clients' _read_mirror_value: a file any other user could read is refused).
    None when absent, unreadable, insecure or empty."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o077:
            log("KEY_ID_MIRROR_INSECURE mode=%o path=%s" % (mode, path))
            return None
        with open(path) as f:
            return (json.load(f).get("value") or "").strip() or None
    except (OSError, ValueError):
        return None


def kalshi_key_id():
    """Key id: the unit's own environment, then the BW mirror, then the
    operative /etc env file. Never the foregone tree."""
    from_env = os.environ.get("KALSHI_KEY_ID")
    if from_env:
        return from_env
    from_mirror = _key_id_from_mirror(KEY_ID_MIRROR)
    if from_mirror:
        return from_mirror
    return _key_id_from_file(KEY_ID_ENV_FILE)


def ws_auth_headers():
    """RSA-PSS signed handshake headers (docs: WS auth required even for
    public channels; read-only market data use only, never logged)."""
    key_id = kalshi_key_id()
    if not key_id or not os.path.exists(KEY_PATH):
        return {}
    with open(KEY_PATH, "rb") as f:
        privkey = serialization.load_pem_private_key(f.read(), password=None)
    ts_ms = str(now_ms())
    msg = ("%sGET%s" % (ts_ms, WS_PATH)).encode()
    sig = privkey.sign(
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        "KALSHI-ACCESS-TIMESTAMP": ts_ms,
    }
# OUT_DIR is an env knob (empty default -> the live tree) so a bounded smoke
# run can write elsewhere and never touch the recorder unit's tree.
OUT_DIR = os.environ.get("KALSHI_DEPTH_OUT_DIR", "/tmp/opencode/collected/kalshi_depth")
SERIES = ["KXBTC15M", "KXETH15M"]
REFRESH_S = 300
SILENCE_S = 60
MAX_SNAPSHOT_RESYNCS = 5  # in-place repairs per connection; the next one reconnects
HEARTBEAT_S = 60

# L2 capture: record the FULL reconstructed ladder (every level per side) on
# every applied message instead of the top-of-book summary, so per-snapshot
# depth and the queue-position work (reference-price walk, discount^k scoring,
# our own client_order_id-tagged fills) become possible on our own tape.
# Default OFF: the L1 tape is unchanged and the flag is an env knob with an
# empty default, so the repo .env stays at production defaults.
# shortcut: real-time mode only - conflated mode (update_interval_ms=100/1000)
# loses the per-change granularity queue reconstruction needs; revisit when the
# L2 disk rate is measured against the retention envelope.
L2_RECORD = os.environ.get("KALSHI_L2_RECORD", "").strip().lower() in (
    "1", "true", "yes", "on")

os.makedirs(OUT_DIR, exist_ok=True)
LOG_PATH = os.path.join(OUT_DIR, "recorder.log")
PID_PATH = os.path.join(OUT_DIR, "recorder.pid")


def now_ms():
    return int(time.time() * 1000)


def log(msg):
    # LOG_PATH sits inside OUT_DIR - the same volume that fills. An unwritable
    # or full log must never kill the heartbeat that reports the failure:
    # ENOSPC killed the 4h22m gap's observability, 485f464 made the failure
    # loud, and this keeps it loud AND alive (stderr reaches the journal).
    try:
        with open(LOG_PATH, "a") as f:
            f.write("%d %s\n" % (now_ms(), msg))
            f.flush()
    except OSError:
        try:
            sys.stderr.write("%d %s\n" % (now_ms(), msg))
            sys.stderr.flush()
        except Exception:
            pass


def discover():
    tickers = set()
    for s in SERIES:
        url = "%s/markets?series_ticker=%s&status=open&limit=100" % (BASE, s)
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
            for m in data.get("markets", []):
                tickers.add(m["ticker"])
        except Exception as e:
            log("DISCOVER_ERR series=%s err=%r" % (s, e))
    return sorted(tickers)


class Recorder:
    def __init__(self):
        self.books = {}  # ticker -> {"yes": {cents: size}, "no": {...}}
        # ticker -> (recv_ms, mid_cents) of the last LOGGED top-of-book row.
        # Attached to trade rows so 1s/3s/10s post-fill markouts are computable
        # from the recorder's own output; the age bound keeps a stale mid off
        # a fill it did not describe.
        self.last_top = {}
        self.files = {}
        self.books_logged = 0
        self.l2_logged = 0
        self.trades_logged = 0
        self.seq_gaps = 0
        self.last_data_ms = 0      # last data message, across connections
        self.gap_pending = False   # a reconnect happened, hole not yet closed
        self.gaps = 0              # measured reconnect holes
        self.gap_max_ms = 0
        self.refreshes = 0        # 5-min refresh ticks that ran
        self.resyncs = 0          # refresh ticks that actually changed the set
        # A restart used to cost a measured 25-35s hole. Two processes run
        # against one lock: the standby keeps its websocket live and discards
        # rows; when the primary dies it takes the lock and starts writing
        # within ~100ms. Discarding (rather than buffering) is what guarantees
        # the tape can never contain a duplicate row from two writers.
        self.standby = False
        self.promoted_ms = None
        self._lock_checked_at = 0.0  # monotonic ts of the last takeover check
        # The takeover guard belongs to the primary/standby LOCK REGIME that
        # main() establishes. A Recorder built outside it (a test, a one-off
        # probe) has no lock to lose and must never yield to an unrelated
        # process that happens to own the path's lock file.
        self._lock_regime = False
        self.snapshot_resyncs = 0   # in-place book repairs on this connection
        self.tick_count = 0
        self._size_checked = {}  # (series, kind) -> ms of the last getsize
        # GAP 2026-12-04: books_logged/trades_logged used to count rows the
        # write path ATTEMPTED, so a failing write reported health. They now
        # count rows actually written (incremented only on _write success),
        # and last_write_ms/write_fails make a stale or failing write path
        # visible in the heartbeat.
        self.last_write_ms = 0
        self.write_fails = 0

    def _fh(self, series, kind):
        key = (series, kind)
        fp = self.files.get(key)
        if fp is None:
            return self._open(key, series, kind)
        # AUDIT 10 (Delta, 2026-12-04): one os.path.getsize per record
        # (~1700/s) for a cap that only matters once per segment. Check per
        # file every SIZE_CHECK_MS; a rotation just happens up to 5s late
        # (a few MB of overshoot against a 400MB cap).
        if now_ms() - self._size_checked.get(key, 0) < SIZE_CHECK_MS:
            return self.files[key]
        self._size_checked[key] = now_ms()
        try:
            if os.path.getsize(fp.name) >= ROLL_BYTES:
                fp.close()
                __roll__(fp.name)
                self.files[key] = open(fp.name, "a")
        except OSError as e:
            # GAP 2026-12-04: the roll branch used to swallow OSError with a
            # bare pass, which left a closed/stale handle cached in
            # self.files - every later write for this family then failed
            # while the heartbeat still reported health. Drop the handle so
            # the next write reopens from scratch, and log the failure.
            log("ROLL_FAIL path=%s err=%r" % (fp.name, e))
            self.files.pop(key, None)
            return None
        return self.files[key]

    def _open(self, key, series, kind):
        path = os.path.join(OUT_DIR, "%s_%s.jsonl" % (kind, series.lower()))
        __roll__(path)
        # A prior process killed mid-write leaves this file ending without a
        # newline; appending would glue the first new row onto it and lose
        # both silently. repair before the append.
        recorder_retention.ensure_line_terminated(path, log=log)
        try:
            fp = open(path, "a")
        except OSError as e:
            log("OPEN_FAIL path=%s err=%r" % (path, e))
            return None
        self.files[key] = fp
        return fp

    def _series(self, ticker):
        for s in SERIES:
            if ticker.startswith(s):
                return s
        return None

    @staticmethod
    def _fp(s):
        # fixed-point "300.00" contract counts -> exact int centi-contracts
        return int(round(float(s) * 100))

    @staticmethod
    def _contracts(n):
        return n / 100.0

    def _write(self, series, kind, rec):
        """Append one row; True only when the row is on disk. A failure is
        logged with its path and errno and never propagates into the event
        loop, so one bad volume cannot turn into a silent capture gap
        (GAP 2026-12-04)."""
        if self.standby:
            return False  # discard: the primary owns the file
        # Defense in depth (GAP 2026-12-10, the standby-twin incident): if another
        # LIVE process now holds the lock, this one adopts standby permanently and
        # stops writing. This is what stops a process that started as primary
        # (before the lock's owner was visible) from appending to a ROLLED inode:
        # the roll renames the path and never reopens for other holders of the old
        # descriptor, so without this guard a stale fd writes to the renamed file
        # with no size check and no roll - which is how one segment reached 1772 MB
        # against a 300 MB cap.
        # THROTTLED to one lock read per second: _write runs per record
        # (~1500/s measured), so an unthrottled read here is hot-path syscall I/O
        # for a check that only needs to notice a takeover within a second.
        now = time.monotonic()
        if (self._lock_regime
                and now - self._lock_checked_at >= _LOCK_RECHECK_SECONDS):
            self._lock_checked_at = now
            # Resolved from OUT_DIR at CALL time, never from the import-time
            # LOCK_PATH: that constant is frozen from the module's own OUT_DIR,
            # so a recorder started against a different directory would read the
            # wrong lock and silently yield to a process it has nothing to do
            # with (four pre-existing tests broke exactly that way).
            lock_path = os.path.join(OUT_DIR, ".recorder.lock")
            try:
                with open(lock_path, "r") as lf:
                    saved = lf.read().strip()
                if saved:
                    lock_pid = int(saved)
                    if lock_pid != os.getpid() and _pid_alive(lock_pid):
                        self.standby = True   # the top guard handles the rest
                        return False
            except (ValueError, OSError):
                pass  # malformed/absent lock file: proceed without the PID guard
        path = os.path.join(OUT_DIR, "%s_%s.jsonl" % (kind, series.lower()))
        fh = self._fh(series, kind)
        if fh is None:
            self.write_fails += 1
            return False
        try:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fh.flush()
        except OSError as e:
            self.write_fails += 1
            log("WRITE_FAIL path=%s err=%r" % (path, e))
            if e.errno == errno.ENOSPC:
                self._discard_full_volume_file(series, kind, path, fh)
            return False
        self.last_write_ms = now_ms()
        return True

    def _discard_full_volume_file(self, series, kind, path, fh):
        """ENOSPC leaves the file the append opened behind: open(path, "a")
        creates the segment and the write is what fails, so a full volume
        accumulates 0-byte segments. A 0-byte family file is also
        indistinguishable from a legitimately empty new series on restart,
        and retention would then compress it as cold evidence (67 such files
        were found, timestamp-correlated with the Dec-3 14:31-14:45Z and
        Dec-4 01:46Z ENOSPC windows).

        The handle is dropped too: it points at an unlinked inode, so
        keeping it would silently swallow every later row of this family.
        Best effort and never raises - a volume with no room to write often
        has no room to unlink, so the loud WRITE_FAIL stays the signal.

        shortcut: only a 0-byte file is removed. A non-empty segment holds
        irreplaceable evidence and is never deleted here.
        """
        try:
            fh.close()
        except OSError:
            pass
        self.files.pop((series, kind), None)
        try:
            if os.path.getsize(path) == 0:
                os.unlink(path)
        except OSError as e:
            log("WRITE_ENOSPC_UNLINK_FAIL path=%s err=%r" % (path, e))

    def _top(self, ticker):
        b = self.books.get(ticker)
        if not b:
            return None
        bids = sorted(b["yes"].items(), key=lambda kv: -kv[0])[:2]
        # NO bids at no_price are YES asks at 100 - no_price (cents)
        asks = sorted(
            ((100 - p, s) for p, s in b["no"].items()), key=lambda kv: kv[0]
        )[:2]
        return bids, asks

    def _ladder(self, ticker):
        """Full reconstructed book: [[price_cents, size], ...] per side, YES
        side bid-ordered, NO side mapped to YES-ask prices (100 - no_price)."""
        b = self.books.get(ticker)
        if not b:
            return None
        yes = [[p, s] for p, s in sorted(b["yes"].items(), key=lambda kv: -kv[0])]
        # NO side mapped to YES-ask prices and ordered best-ask-first, the same
        # direction _top's summarized ask ladder uses (Gamma's second-pass
        # should-fix, 2026-12-04: sort by the mapped price, not the raw NO bid).
        no = sorted(([100 - p, s] for p, s in b["no"].items()),
                    key=lambda kv: kv[0])
        return yes, no

    def log_l2(self, msg, recv_ms):
        """One FULL-LADDER row (every level per side) on every applied message,
        plus the delta's raw fields - client_order_id included, so our own
        resting fills are identifiable in the same stream. L2 mode only."""
        ticker = msg.get("market_ticker", "")
        series = self._series(ticker)
        if not series:
            return
        ladder = self._ladder(ticker)
        if ladder is None:
            return
        rec = {
            "ts": recv_ms,
            "ticker": ticker,
            "type": "l2",
            "yes": ladder[0],
            "no": ladder[1],
            "price_dollars": msg.get("price_dollars"),
            "delta_fp": msg.get("delta_fp"),
            "side": msg.get("side"),
            "client_order_id": msg.get("client_order_id"),
            "ts_ms": msg.get("ts_ms"),
        }
        if self._write(series, "l2", rec):
            self.l2_logged += 1

    def log_book(self, ticker, recv_ms):
        series = self._series(ticker)
        if not series:
            return
        top = self._top(ticker)
        if top is None:
            return
        bids, asks = top
        yb = bids[0][0] if bids else None
        ybs = self._contracts(bids[0][1]) if bids else None
        ya = asks[0][0] if asks else None
        yas = self._contracts(asks[0][1]) if asks else None
        rec = {
            "ts": recv_ms,
            "ticker": ticker,
            "yes_bid": yb,
            "yes_bid_size": ybs,
            "yes_ask": ya,
            "yes_ask_size": yas,
            "bid_l1": yb,
            "bid_s1": ybs,
            "ask_l1": ya,
            "ask_s1": yas,
        }
        if self._write(series, "book", rec):
            self.books_logged += 1
        if yb is not None and ya is not None:
            # PROBABILITY units: the markout tool's contract is probability
            # (mid_fill/100 == book-derived mid). Storing cents here measured
            # a 2834-cent mean adverse move on the first real sample - that
            # number was the unit mismatch itself, not a markout.
            self.last_top[ticker] = (recv_ms, (yb + ya) / 200.0)

    def apply_snapshot(self, msg):
        t = msg["market_ticker"]
        book = {"yes": {}, "no": {}}
        for side, key in (("yes", "yes_dollars_fp"), ("no", "no_dollars_fp")):
            for price_s, size_s in msg.get(key, []) or []:
                p = int(round(float(price_s) * 100))
                book[side][p] = self._fp(size_s)
        self.books[t] = book

    def apply_delta(self, msg):
        t = msg["market_ticker"]
        if t not in self.books:
            # delta without a local book: cannot reconstruct silently
            return False
        side = msg["side"]
        p = int(round(float(msg["price_dollars"]) * 100))
        d = self._fp(msg["delta_fp"])
        lvl = self.books[t][side]
        lvl[p] = lvl.get(p, 0) + d
        if lvl[p] <= 0:
            lvl.pop(p, None)
        return True

    def log_trade(self, msg, recv_ms):
        t = msg.get("market_ticker", "")
        series = self._series(t)
        if not series:
            return
        rec = {
            "ts": msg.get("ts_ms", recv_ms),
            "recv_ts": recv_ms,
            "ticker": t,
            "price": int(round(float(msg["yes_price_dollars"]) * 100))
            if isinstance(msg.get("yes_price_dollars"), str)
            else msg.get("price"),
            "size": self._contracts(self._fp(msg["count_fp"]))
            if msg.get("count_fp") else msg.get("size"),
            "side": msg.get("taker_side", msg.get("side")),
            "raw": msg,
        }
        # mid_fill / orderbook_ts let the recorded tape compute 1s/3s/10s
        # post-fill markouts. Attached only from a top-of-book row logged at
        # or before this fill and no older than MARKOUT_BOOK_MAX_AGE_MS; when
        # no such row exists the keys are OMITTED, because a missing
        # measurement is missing, never null and never 0.
        top = self.last_top.get(t)
        if (top is not None and top[0] <= recv_ms
                and (recv_ms - top[0]) <= MARKOUT_BOOK_MAX_AGE_MS):
            rec["orderbook_ts"] = top[0]
            rec["mid_fill"] = top[1]
        if self._write(series, "trade", rec):
            self.trades_logged += 1


def subscribe_payload(tickers):
    """The documented subscription shape, pinned by a test: an id-only
    subscribe (market_id/market_ids) is ACKNOWLEDGED and then delivers nothing
    - the silent-empty failure mode. market_tickers is the only selector that
    streams."""
    return {
        "id": 1,
        "cmd": "subscribe",
        "params": {
            "channels": ["orderbook_delta", "trade"],
            "market_tickers": sorted(tickers),
        },
    }


def ack_sid(m):
    """(sid, channel) from a subscribe ack. Kalshi nests both:
    {"type":"subscribed","msg":{"channel":"orderbook_delta","sid":1}}.
    Reading only the top level logged sid=None on every ack and left the
    no-drop update_subscription path with no id to target."""
    msg = m.get("msg") if isinstance(m.get("msg"), dict) else {}
    sid = m.get("sid") if m.get("sid") is not None else msg.get("sid")
    return sid, msg.get("channel")


def update_payload(sid, tickers, action, req_id=2):
    """The documented no-drop rotation path (docs.kalshi.com orderbook-updates):
    update_subscription add_markets/delete_markets changes the market set on
    the EXISTING subscription, so the 5-minute ticker refresh no longer costs
    a reconnect. A repeated subscribe does NOT resend snapshots for markets
    already subscribed; add_markets does send a snapshot for each added one."""
    return {
        "id": req_id,
        "cmd": "update_subscription",
        "params": {"sids": [sid], "market_tickers": sorted(tickers),
                   "action": action},
    }


def refresh_diff(current, fresh):
    """(add, drop) between the subscribed set and the freshly discovered one.
    Both empty means the market set is unchanged, so the refresh must NOT
    touch the connection at all."""
    cur, new = set(current), set(fresh)
    return sorted(new - cur), sorted(cur - new)


LOCK_PATH = os.path.join(OUT_DIR, ".recorder.lock")
# How often a writer re-reads the lock to notice a takeover. One second bounds
# the damage of a duplicate writer to one second of rows while keeping the
# per-record write path free of a syscall on every call.
_LOCK_RECHECK_SECONDS = 1.0


def _pid_alive(pid):
    """Reuse recorder_retention's PID check: false if ESRCH, true if EPERM,
    otherwise the process is alive.  Called after flock is held so we know
    we are the sole prover of liveness for this inode."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        return e.errno != errno.ESRCH  # not alive: False when ESRCH, True otherwise
    return True


def try_primary():
    """Take the writer lock, or None if another recorder already holds it.

    flock is released by the kernel when the process dies, so a killed
    primary cannot leave a stale lock behind.

    Additionally, the lock file records the holding process PID.  If another
    process holds the lock and its PID is still alive, the new process must
    not acquire the lock - this prevents a standby twin from promoting when
    a reclaim deletes the live lock file, which would make the cold segment
    not cold and trigger zstd exit 27.
    """
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as e:
        log("LOCK_OPEN_FAIL %r" % (e,))
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None

    # Check the lock file for a held PID; if another process lives, yield
    try:
        with open(LOCK_PATH, "r") as lf:
            saved = lf.read().strip()
        if saved:
            lock_pid = int(saved)
            if lock_pid != os.getpid() and _pid_alive(lock_pid):
                # Another process holds the lock and is still alive - do not
                # usurp it.  Release our flock and stay standby.
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                return None
    except (ValueError, OSError):
        pass  # malformed lock file: proceed without PID guard

    # Record our PID in the lock file so later invocations can validate liveness
    try:
        with open(LOCK_PATH, "w") as lf:
            lf.write(str(os.getpid()))
    except OSError:
        pass

    return fd


class Reconnect(Exception):
    pass


def gap_action(sid, book_sid, resyncs, cap=MAX_SNAPSHOT_RESYNCS):
    """A book gap is repairable in place with get_snapshot; the trade
    channel has no documented in-place repair, so a trade gap reconnects
    (a get_snapshot there would clear the book for nothing)."""
    if book_sid is None or sid != book_sid or resyncs >= cap:
        return "reconnect"
    return "resync"


def record_book_msg(rec, typ, msg, recv_ms):
    """Apply one book message and write BOTH series.

    The old if/else made L2 a replacement for the L1 book tape, so a unit
    with KALSHI_L2_RECORD=1 stopped writing book_*.jsonl entirely while the
    heartbeat (which counted l2 rows as "books") still reported health.
    Measured 2026-12-05: the promoted primary's book file was dead for
    minutes while it reported 422 books/s.
    """
    if typ == "orderbook_snapshot":
        rec.apply_snapshot(msg)
    elif not rec.apply_delta(msg):
        return
    rec.log_book(msg["market_ticker"], recv_ms)
    if L2_RECORD:
        rec.log_l2(msg, recv_ms)


async def run_connection(rec, tickers, deadline_ms):
    # Review fix 2026-12-05: the in-place repair counter is PER CONNECTION.
    # It used to be lifetime-of-process and incremented on every gap, so
    # after five reconnects every later book gap reconnected forever and
    # snap_resyncs equalled seq_gaps.
    rec.snapshot_resyncs = 0
    headers = ws_auth_headers()
    if not headers:
        log("AUTH_UNAVAILABLE: no key id / private key, cannot pass WS handshake")
    async with websockets.connect(WS_URL, max_size=2**23,
                                  additional_headers=headers) as ws:
        log("CONNECTED tickers=%d" % len(tickers))
        await ws.send(json.dumps(subscribe_payload(tickers)))
        last_seq = {}  # sid -> seq
        sid = None
        sids = {}  # channel -> sid: orderbook_delta and trade are SEPARATE
        current = set(tickers)
        while True:
            if now_ms() > deadline_ms:
                # Kalshi: a repeated subscribe does not resend snapshots for
                # markets already subscribed, so the old code's 5-minute
                # reconnect was the only way to pick up a rotated window - at
                # the cost of ~2-3s of missing book data 288 times a day.
                # update_subscription changes the set on the SAME connection.
                fresh = await asyncio.to_thread(discover)
                rec.refreshes += 1
                add, drop = refresh_diff(current, fresh)
                if not add and not drop:
                    # A silent no-op is indistinguishable from a path that
                    # never ran, so the tick is counted and reported.
                    log("REFRESH_NOOP tickers=%d" % len(current))
                    deadline_ms = now_ms() + REFRESH_S * 1000
                    continue
                # update_subscription targets exactly ONE subscription, and
                # orderbook_delta and trade have different sids: sending only
                # to the last ack (trade) would leave the BOOK subscription
                # without the rotated window and the book tape silent.
                targets = [sids[c] for c in ("orderbook_delta", "trade")
                           if c in sids]
                if not targets:
                    raise Reconnect("no_sid")
                try:
                    req_id = 2
                    for s_ in targets:
                        if add:
                            await ws.send(json.dumps(
                                update_payload(s_, add, "add_markets", req_id)))
                            req_id += 1
                        if drop:
                            await ws.send(json.dumps(
                                update_payload(s_, drop, "delete_markets", req_id)))
                            req_id += 1
                    current = set(fresh)
                    rec.resyncs += 1
                    log("RESYNC add=%d drop=%d tickers=%d"
                        % (len(add), len(drop), len(current)))
                except Exception as e:
                    log("RESYNC_FAIL %r" % (e,))
                    raise Reconnect("resync_failed")
                deadline_ms = now_ms() + REFRESH_S * 1000
                continue
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=SILENCE_S)
            except asyncio.TimeoutError:
                raise Reconnect("silence")
            recv_ms = now_ms()
            try:
                m = json.loads(raw)
            except Exception:
                log("BAD_JSON len=%d" % len(raw))
                continue
            typ = m.get("type")
            if typ in ("subscribed", "ok"):
                got, chan = ack_sid(m)
                if got is not None:
                    sid = got
                    if chan:
                        sids[chan] = got
                log("SUBSCRIBED sid=%s channel=%s" % (sid, chan))
                continue
            if typ == "error":
                log("WS_ERROR %s" % json.dumps(m)[:300])
                raise Reconnect("error")
            if typ == "unsubscribed":
                log("UNSUBSCRIBED %s" % json.dumps(m)[:200])
                raise Reconnect("unsubscribed")
            if rec.standby and recv_ms - (rec.promoted_ms or 0) >= 100:
                # 100ms throttle: the check is a non-blocking flock, but there
                # is no reason to attempt it per message.
                fd = try_primary()
                if fd is not None:
                    rec.standby = False
                    rec.promoted_ms = recv_ms
                    log("PROMOTED standby->primary pid=%d" % os.getpid())
            if typ not in ("orderbook_snapshot", "orderbook_delta", "trade"):
                continue
            if rec.gap_pending and rec.standby:
                rec.gap_pending = False  # a standby's own reconnects are not
                # the tape's gaps; promotion starts from a live connection
            if rec.gap_pending:
                if rec.last_data_ms:
                    hole = recv_ms - rec.last_data_ms
                    rec.gaps += 1
                    rec.gap_max_ms = max(rec.gap_max_ms, hole)
                    log("GAP_END ms=%d" % hole)
                else:
                    log("GAP_END ms=unknown (no prior data)")
                rec.gap_pending = False
            rec.last_data_ms = recv_ms
            sid = m.get("sid")
            seq = m.get("seq")
            if sid is not None and seq is not None:
                exp = last_seq.get(sid)
                if exp is not None and seq != exp + 1:
                    rec.seq_gaps += 1
                    book_sid = sids.get("orderbook_delta")
                    # docs.kalshi.com/websockets/orderbook-updates: "If you
                    # detect a gap, request get_snapshot for all subscribed
                    # markets". A reconnect also resyncs but costs the whole
                    # connection; get_snapshot keeps the socket and replaces
                    # the book from the venue's own snapshot. Only IN-PLACE
                    # repairs count toward the cap, so a lifetime of
                    # trade-gap reconnects cannot consume it.
                    if gap_action(sid, book_sid, rec.snapshot_resyncs) != "resync":
                        log("SEQ_GAP sid=%s expected=%d got=%s action=reconnect"
                            % (sid, exp + 1, seq))
                        raise Reconnect("seq_gap")
                    rec.snapshot_resyncs += 1
                    log("SEQ_GAP sid=%s expected=%d got=%s action=resync resync=%d"
                        % (sid, exp + 1, seq, rec.snapshot_resyncs))
                    rec.books.clear()  # never apply a delta to a stale book
                    await ws.send(json.dumps(
                        update_payload(book_sid, current, "get_snapshot",
                                       req_id=3)))
                    last_seq.pop(sid, None)
                    continue
                last_seq[sid] = seq
            if typ in ("orderbook_snapshot", "orderbook_delta"):
                record_book_msg(rec, typ, m["msg"], recv_ms)
            elif typ == "trade":
                rec.log_trade(m["msg"], recv_ms)


def heartbeat_fields(rec, last_b, last_t):
    """One heartbeat line. Pure so the row-age signal is testable without
    running the event loop (GAP 2026-12-04)."""
    bps = (rec.books_logged - last_b) / HEARTBEAT_S
    tps = (rec.trades_logged - last_t) / HEARTBEAT_S
    # row_age_s: age of the last row ACTUALLY written; -1.0 when none ever
    # landed. A stale file must be visible here, not inferred from silence.
    age_s = ((now_ms() - rec.last_write_ms) / 1000.0
             if rec.last_write_ms else -1.0)
    return (
        "HEARTBEAT books_logged=%d trades_logged=%d l2_logged=%d "
        "books/s=%.1f trades/s=%.1f "
        "mode=%s seq_gaps=%d snap_resyncs=%d gaps=%d gap_max_ms=%d "
        "refreshes=%d resyncs=%d "
        "tickers=%d row_age_s=%.1f write_fails=%d"
        % (rec.books_logged, rec.trades_logged, rec.l2_logged, bps, tps,
           "standby" if rec.standby else "primary", rec.seq_gaps,
           rec.snapshot_resyncs, rec.gaps, rec.gap_max_ms, rec.refreshes,
           rec.resyncs,
           rec.tick_count, age_s, rec.write_fails)
    )


async def heartbeat(rec):
    last_b = last_t = 0
    while True:
        await asyncio.sleep(HEARTBEAT_S)
        log(heartbeat_fields(rec, last_b, last_t))
        last_b, last_t = rec.books_logged, rec.trades_logged


async def main():
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    rec = Recorder()
    rec._lock_regime = True   # the takeover guard is armed from here on
    lock_fd = try_primary()
    if lock_fd is None:
        rec.standby = True
        log("STANDBY another recorder holds the lock pid=%d" % os.getpid())
    else:
        log("PRIMARY lock acquired pid=%d" % os.getpid())
    hb = asyncio.create_task(heartbeat(rec))
    while True:
        tickers = discover()
        rec.tick_count = len(tickers)
        if not tickers:
            log("NO_OPEN_MARKETS waiting 60s")
            await asyncio.sleep(60)
            continue
        deadline = now_ms() + REFRESH_S * 1000
        try:
            await run_connection(rec, tickers, deadline)
        except Reconnect as e:
            log("RECONNECT reason=%s" % e)
            rec.gap_pending = True
        except Exception as e:
            log("CONN_ERR %s" % str(e)[:200])
        await asyncio.sleep(2)
    hb.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
