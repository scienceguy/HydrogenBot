#!/usr/bin/env python3
"""
Zero-Bloat Dual-Mode Streamer for TeraBox .zst / .tar.zst Recorder Archives
- Mode 1 (Primary): `rclone lsjson` + `rclone cat` piped directly into `zstandard` in memory
- Mode 2 (Fallback): TeraBox PCS API (`rest/2.0/pcs/file?method=download`) HTTP streaming
- Optional 512 MB bounded local LRU slice cache in /tmp/sigma-scratch/zst_cache
"""

import io
import json
import logging
import os
import subprocess
import tarfile
import tempfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterator

import zstandard as zstd

log = logging.getLogger(__name__)

RCLONE_REMOTE = os.getenv("TERABOX_RCLONE_REMOTE", "terabox:l2_data").rstrip("/")
PCS_DIR = os.getenv("TERABOX_PCS_DIR", "/hydrogenbot-recorders").rstrip("/")
TERABOX_BDUSS = os.getenv("TERABOX_BDUSS", "")
TERABOX_NDUS = os.getenv("TERABOX_NDUS", "")

# Actual TeraBox layout observed on the rclone remote: venue subdirectories under l2_data.
VENUE_SUBDIRS = {"kalshi": "kalshi_depth", "polymarket_us": "polymarket_us"}

CACHE_DIR = Path("/tmp/sigma-scratch/zst_cache")
MAX_CACHE_BYTES = 512 * 1024 * 1024  # 512 MB hard disk cap
RCLONE_CAT_TIMEOUT_SEC = int(os.environ.get("TERABOX_RCLONE_TIMEOUT_SEC", "600"))


def enforce_cache_cap() -> None:
    """Evict oldest cached archives if /tmp/sigma-scratch/zst_cache exceeds 512 MB."""
    if not CACHE_DIR.exists():
        return
    files = sorted((p for p in CACHE_DIR.glob("*") if p.is_file()),
                   key=lambda p: p.stat().st_mtime)
    total_size = sum(p.stat().st_size for p in files)
    while total_size > MAX_CACHE_BYTES and files:
        victim = files.pop(0)
        sz = victim.stat().st_size
        victim.unlink(missing_ok=True)
        total_size -= sz


def _rclone_available() -> bool:
    try:
        res = subprocess.run(["rclone", "version"], capture_output=True, text=True, timeout=5)
        return res.returncode == 0
    except Exception:
        return False


def _venue_remote(venue: str) -> str:
    sub = VENUE_SUBDIRS.get(venue.lower())
    if sub and not RCLONE_REMOTE.endswith("/" + sub):
        return f"{RCLONE_REMOTE}/{sub}"
    return RCLONE_REMOTE


def list_manifest_zst(venue: str, limit: int | None = None) -> list[str]:
    """Return newest-first .zst paths from the shipped tape manifest for a venue.

    The manifest is the 100%-coverage archive inventory built by
    tools/edge_search/build_terabox_tape_manifest.py. Prefer it over a live
    rclone listing whenever it is present; fall back to rclone on absence.
    """
    manifest = Path("/opt/HydrogenBot/tools/edge_search/tape_manifest.json")
    if not manifest.is_file():
        return []
    try:
        doc = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows = doc.get("archives") or doc.get("entries") or []
    low = venue.lower()
    tokens = ("kalshi",) if low == "kalshi" else ("poly", "polymarket")
    matches = []
    for row in rows:
        path = str(row.get("remote_path", ""))
        if not path.lower().endswith(".zst"):
            continue
        if str(row.get("venue", "")).lower() == low or any(tok in path.lower() for tok in tokens):
            matches.append(row)
    matches.sort(key=lambda r: (str(r.get("mod_time") or r.get("end_utc") or ""),
                                str(r.get("remote_path", ""))), reverse=True)
    if limit is not None:
        matches = matches[:limit]
    return [str(r["remote_path"]) for r in matches if r.get("remote_path")]


def list_rclone_zst(venue: str, limit: int | None = None) -> list[str]:
    """List newest .zst / .tar.zst paths on the rclone remote matching venue."""
    manifest_paths = list_manifest_zst(venue, limit=limit)
    if manifest_paths:
        return manifest_paths

    remote = _venue_remote(venue)
    using_venue_subdir = remote != RCLONE_REMOTE
    cmd = ["rclone", "lsjson", "--recursive", "--files-only", remote]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        entries = json.loads(res.stdout or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []

    tokens = ("kalshi",) if venue.lower() == "kalshi" else ("poly", "polymarket")
    matches = [
        e for e in entries
        if e.get("Path", "").lower().endswith(".zst")
        and (using_venue_subdir or any(tok in e.get("Path", "").lower() for tok in tokens))
    ]
    matches.sort(key=lambda e: e.get("ModTime", ""), reverse=True)
    return [f"{remote}/{m['Path']}" for m in (matches if limit is None else matches[:limit])]


def list_pcs_zst(venue: str, limit: int | None = None) -> list[str]:
    """List newest .zst / .tar.zst paths via TeraBox PCS API (`method=list`)."""
    if not (TERABOX_BDUSS or TERABOX_NDUS):
        raise RuntimeError("TERABOX_BDUSS / TERABOX_NDUS not configured for PCS API fallback.")

    params = urllib.parse.urlencode({
        "method": "list",
        "app_id": "250528",
        "dir": PCS_DIR,
        "order": "time",
        "desc": "1",
        "limit": "10000",
    })
    url = f"https://terabox.com/rest/2.0/pcs/file?{params}"
    cookie_parts = []
    if TERABOX_BDUSS:
        cookie_parts.append(f"BDUSS={TERABOX_BDUSS}")
    if TERABOX_NDUS:
        cookie_parts.append(f"ndus={TERABOX_NDUS}")

    req = urllib.request.Request(
        url,
        headers={
            "Cookie": "; ".join(cookie_parts),
            "User-Agent": "Mozilla/5.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="ignore"))

    tokens = ("kalshi",) if venue.lower() == "kalshi" else ("poly", "polymarket")
    files = [
        item["path"]
        for item in payload.get("list", [])
        if item.get("isdir", 0) == 0
        and item.get("path", "").lower().endswith(".zst")
        and any(tok in item.get("path", "").lower() for tok in tokens)
    ]
    return files if limit is None else files[:limit]


def _iter_decompressed_lines(raw_byte_stream, is_tar: bool) -> Iterator[dict]:
    """Decompress .zst or .tar.zst and yield JSON dicts incrementally.

    Non-tar archives stream line-by-line; tar archives spill to a bounded
    temporary file so large multi-GB payloads cannot exhaust RAM.
    """
    if isinstance(raw_byte_stream, (bytes, bytearray)):
        raw_byte_stream = io.BytesIO(raw_byte_stream)
    dctx = zstd.ZstdDecompressor()
    with dctx.stream_reader(raw_byte_stream) as reader:
        if is_tar:
            with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as spool:
                while True:
                    chunk = reader.read(1024 * 1024)
                    if not chunk:
                        break
                    spool.write(chunk)
                spool.seek(0)
                with tarfile.open(fileobj=spool, mode="r:") as tar:
                    for member in tar:
                        if not member.isfile():
                            continue
                        extracted = tar.extractfile(member)
                        if extracted is None:
                            continue
                        with extracted:
                            for raw_line in extracted:
                                line = raw_line.strip()
                                if not line:
                                    continue
                                try:
                                    yield json.loads(line.decode("utf-8", errors="ignore"))
                                except (json.JSONDecodeError, UnicodeDecodeError):
                                    continue
        else:
            text = io.TextIOWrapper(reader, encoding="utf-8", errors="ignore")
            for line in text:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


def stream_remote_zst(remote_path: str, use_rclone: bool = True) -> Iterator[dict]:
    """Stream JSON records directly from rclone (`rclone cat`) or TeraBox PCS API."""
    is_tar = remote_path.lower().endswith((".tar.zst", ".tzst"))

    if use_rclone:
        proc = subprocess.Popen(
            ["rclone", "cat", remote_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if proc.stdout is None:
            raise RuntimeError("rclone stdout pipe unavailable")

        def _timeout_kill() -> None:
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(RCLONE_CAT_TIMEOUT_SEC, _timeout_kill)
        timer.daemon = True
        timer.start()
        try:
            yield from _iter_decompressed_lines(proc.stdout, is_tar=is_tar)
        finally:
            timer.cancel()
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
    else:
        params = urllib.parse.urlencode({
            "method": "download",
            "app_id": "250528",
            "path": remote_path,
        })
        url = f"https://terabox.com/rest/2.0/pcs/file?{params}"
        cookie_parts = []
        if TERABOX_BDUSS:
            cookie_parts.append(f"BDUSS={TERABOX_BDUSS}")
        if TERABOX_NDUS:
            cookie_parts.append(f"ndus={TERABOX_NDUS}")

        req = urllib.request.Request(
            url,
            headers={
                "Cookie": "; ".join(cookie_parts),
                "User-Agent": "Mozilla/5.0",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            yield from _iter_decompressed_lines(resp, is_tar=is_tar)


def _env_file_list(name, defaults):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(defaults)
    return [part for part in raw.split(os.pathsep) if part]


LOCAL_VENUE_FILES = {
    "kalshi": _env_file_list("HBOT_LOCAL_KALSHI_TAPES", [
        "/tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl",
        "/tmp/opencode/collected/kalshi_depth/book_kxeth15m.jsonl",
        "/tmp/opencode/collected/kalshi_depth/l2_kxbtc15m.jsonl",
        "/tmp/opencode/collected/kalshi_depth/l2_kxeth15m.jsonl",
    ]),
    "polymarket_us": _env_file_list("HBOT_LOCAL_POLY_TAPES", [
        "/tmp/opencode/collected/poly_us/book_continuous.jsonl",
        "/tmp/opencode/collected/poly_us/book_deltas.jsonl",
    ]),
}


def _iter_tail_jsonl(path: str, max_bytes: int | None = None) -> Iterator[dict]:
    """Yield JSON records from the tail of a local JSONL file (bounded memory)."""
    if max_bytes is None:
        try:
            mb = max(1, int(os.environ.get("HBOT_LOCAL_TAIL_MB", "30")))
        except ValueError:
            mb = 30
        max_bytes = mb * 1024 * 1024
    p = Path(path)
    if not p.exists():
        return
    size = p.stat().st_size
    start = max(0, size - max_bytes)
    with p.open("rb") as f:
        if start > 0:
            f.seek(start)
            f.readline()  # discard partial line
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                yield json.loads(raw)
            except Exception:
                continue


def _normalize_price(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x > 1.0:
        x /= 100.0
    return x if 0.0 < x < 1.0 else None


def _extract_top_of_book(rec: dict):
    """Extract (bid, ask, bid_size, ask_size, mid) from clean book schemas only."""
    # Kalshi flat book rows: yes_bid/yes_ask cents + sizes.
    if rec.get("yes_bid") is not None and rec.get("yes_ask") is not None:
        bid = _normalize_price(rec.get("yes_bid"))
        ask = _normalize_price(rec.get("yes_ask"))
        if bid is None or ask is None:
            return None
        bs = rec.get("yes_bid_size", rec.get("bid_s1"))
        asz = rec.get("yes_ask_size", rec.get("ask_s1"))
        return bid, ask, bs, asz, None

    # Kalshi L2 array rows: yes=[[cents,size]..] yes bids, no=[[cents,size]..] yes asks.
    if rec.get("yes") and rec.get("no"):
        try:
            bid = _normalize_price(rec["yes"][0][0])
            ask = _normalize_price(rec["no"][0][0])
            bs = rec["yes"][0][1] if len(rec["yes"][0]) > 1 else None
            asz = rec["no"][0][1] if len(rec["no"][0]) > 1 else None
            if bid is not None and ask is not None:
                return bid, ask, bs, asz, None
        except (TypeError, ValueError, IndexError):
            pass

    # Polymarket US ladder rows: ladder.yes_bids / ladder.yes_asks in dollars.
    ladder = rec.get("ladder")
    if isinstance(ladder, dict) and ladder.get("yes_bids") and ladder.get("yes_asks"):
        rec = ladder  # fall through to L2 arrays below

    # Polymarket US L2 arrays: yes_bids/yes_asks in dollars.
    if rec.get("yes_bids") and rec.get("yes_asks"):
        try:
            bid = _normalize_price(rec["yes_bids"][0][0])
            ask = _normalize_price(rec["yes_asks"][0][0])
            bs = rec["yes_bids"][0][1] if len(rec["yes_bids"][0]) > 1 else None
            asz = rec["yes_asks"][0][1] if len(rec["yes_asks"][0]) > 1 else None
            if bid is not None and ask is not None:
                return bid, ask, bs, asz, None
        except (TypeError, ValueError, IndexError):
            pass

    # Polymarket US continuous rows: bestBid / bestAsk.
    if rec.get("bestBid") is not None and rec.get("bestAsk") is not None:
        bid = _normalize_price(rec.get("bestBid"))
        ask = _normalize_price(rec.get("bestAsk"))
        if bid is not None and ask is not None:
            return bid, ask, None, None, None

    # Legacy processed cache rows carrying mid_price directly.
    if rec.get("mid_price") is not None:
        mid = _normalize_price(rec.get("mid_price"))
        if mid is not None:
            bid = _normalize_price(rec.get("best_bid", rec.get("yes_bid")))
            ask = _normalize_price(rec.get("best_ask", rec.get("yes_ask")))
            return bid, ask, None, None, mid

    return None


# Void-run detection (GAP105-01): breakdown of the last _collect_trades call.
# A run where records were seen but zero trades qualified is a VOID measurement
# (no real edge data), never a negative result - last_load_stats["void"] flags it.
last_load_stats: dict = {}


def _extract_record(rec: dict, edge_threshold: float, prob_model=None):
    """Return (entry_price, win_prob, edge) using real book prices + model_prob.

    Fair-probability precedence: record-level model_prob, then a wired
    prob_model(rec) callable (a real repo model), then the volatility-free book
    microprice as the last resort. Entry is at the actionable touch (ask for
    YES, 1-bid for NO), so sub-spread noise cannot fabricate an edge. No
    synthetic shifts.
    """
    tob = _extract_top_of_book(rec)
    if tob is None:
        return None
    bid, ask, bid_size, ask_size, mid_override = tob
    mid = mid_override
    if mid is None:
        if bid is None or ask is None or ask <= bid:
            return None
        mid = (bid + ask) / 2.0
    if not (0.05 <= mid <= 0.95):
        return None

    micro = mid
    if bid is not None and ask is not None and bid_size is not None and ask_size is not None:
        try:
            bs = float(bid_size); asz = float(ask_size)
            if bs > 0 and asz > 0:
                micro = (ask * bs + bid * asz) / (bs + asz)
        except (TypeError, ValueError):
            pass

    raw_mp = rec.get("model_prob")
    if raw_mp is not None:
        try:
            model_prob = float(raw_mp)
        except (TypeError, ValueError):
            model_prob = micro
    elif prob_model is not None:
        # GAP105-01: wired real model; invalid output falls back to microprice.
        try:
            model_prob = float(prob_model(rec))
        except Exception:
            model_prob = micro
    else:
        model_prob = micro
    if not (0.01 <= model_prob <= 0.99):
        return None

    if bid is not None and ask is not None:
        yes_edge = model_prob - ask
        no_edge = (1.0 - model_prob) - (1.0 - bid)  # = bid - model_prob
        if yes_edge >= no_edge:
            edge = yes_edge
            if edge >= edge_threshold:
                return ask, model_prob, edge
        else:
            edge = no_edge
            if edge >= edge_threshold:
                return 1.0 - bid, 1.0 - model_prob, edge
        return None

    edge = model_prob - mid
    if edge >= edge_threshold:
        return mid, model_prob, edge
    if -edge >= edge_threshold:
        return 1.0 - mid, 1.0 - model_prob, -edge
    return None


def _collect_trades(records, max_records: int, edge_threshold: float,
                    prob_model=None):
    prices: list[float] = []
    win_probs: list[float] = []
    trade_edges: list[float] = []
    seen = no_book = 0
    for rec in records:
        seen += 1
        if _extract_top_of_book(rec) is None:
            no_book += 1
            continue
        t = _extract_record(rec, edge_threshold, prob_model=prob_model)
        if t is None:
            continue
        prices.append(t[0]); win_probs.append(t[1]); trade_edges.append(t[2])
        if len(prices) >= max_records:
            break
    last_load_stats.clear()
    last_load_stats.update({
        "records_seen": seen,
        "no_top_of_book": no_book,
        "returned": len(prices),
        # void: real records were measured but none qualified - the run carries
        # no edge information (e.g. microprice fallback on tight spreads).
        "void": seen > 0 and len(prices) == 0,
    })
    if last_load_stats["void"]:
        log.warning(
            "SIGMA OOS VOID: %d records seen, 0 qualifying trades at "
            "edge_threshold=%.4f (%d without top-of-book) - void measurement, "
            "not a negative result", seen, edge_threshold, no_book)
    return prices, win_probs, trade_edges


def load_oos_stream_for_venue(
    venue: str,
    max_records: int = 5000,
    edge_threshold: float = 0.02,
) -> tuple[list[float], list[float], list[float]]:
    """Stream recorded ticks (local collected JSONL first, then TeraBox .zst) and
    return (prices, win_probs, trade_edges) for Out-of-Sample backtesting."""
    enforce_cache_cap()
    venue = venue.lower()

    # Prefer the live local recorder tapes when present (fast, no network stall),
    # unless SIGMA_OOS_SOURCE=terabox explicitly requests the TeraBox archives.
    mode = os.environ.get("SIGMA_OOS_SOURCE", "auto").strip().lower()
    local_files = LOCAL_VENUE_FILES.get(venue, [])
    if mode != "terabox" and any(Path(p).exists() for p in local_files):
        def _local_records():
            for fp in local_files:
                for rec in _iter_tail_jsonl(fp):
                    yield rec
        # Local recorder tapes are authoritative; never fall through to slow remote
        # rclone when they yield zero qualifying trades.
        return _collect_trades(_local_records(), max_records, edge_threshold)

    use_rclone = _rclone_available()
    archives = list_rclone_zst(venue, limit=None) if use_rclone else list_pcs_zst(venue, limit=None)
    if not archives:
        raise FileNotFoundError(f"No .zst recorder archives found on TeraBox for venue='{venue}'.")
    def _remote_records():
        for arc in archives:
            for rec in stream_remote_zst(arc, use_rclone=use_rclone):
                yield rec
    return _collect_trades(_remote_records(), max_records, edge_threshold)
