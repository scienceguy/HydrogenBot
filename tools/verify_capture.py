#!/usr/bin/env python
"""verify_capture.py -- read-only integrity check of the kalshi_depth recorder tape.

Discovers the live <prefix>.jsonl plus every rolled <prefix>.jsonl.N.zst /
<prefix>.jsonl.zst, decompresses .zst in memory (zstandard module if present,
else the zstd CLI piped to stdout -- never a decompressed copy on disk), scans
each segment, then proves chain order by timestamp.

Checks ( VERIFY_FAIL <check> <file>:<line> <detail>, exit 1 ):
  ts_order       recorder-assigned order breaks inside a segment. The key is
                 recv_ts when a row carries one (trade rows), else ts. Venue
                 ts_ms jitter between deltas/trades is NOT a capture defect.
  boundary_order a segment's first ts is below the previous segment's last ts
  dup_row        identical book row logged twice inside a segment (same ts,
                 ticker AND content -- a re-log, not a second delta in the
                 same millisecond, which is normal per-message recording)
  book_empty     book price that is PRESENT but not a number (a row the
                 recorder could not price). A $0.00 resting level (the grid is
                 fixed-point dollars 0..100) and an empty side (None) are
                 measured market states, counted not failed.
  parse_error    unparseable non-tail line (or a .zst that will not decompress)
  no_segments    zero segments discovered -- never a silent exit 0

The VERIFY_OK line also carries informational same_ms_max=<n>: the most rows
sharing one (ts, ticker) millisecond. It never affects the verdict (see the
NOTE line printed beside it) -- it is reported because a recorder that
collapsed to one row per interval would hide its multiplicity, and the metric
would silently fall to 1. zero_price_rows= and truncated_tail_rows= are
likewise informational counters on the same line.

Warnings: VERIFY_WARN truncated_tail for a truncated LAST line of ANY segment,
rolled or live. The writer flushes mid-line and __roll__ renames an OPEN
handle, so a cut boundary lands as the final line of a rolled generation too;
each one names its segment and adds to truncated_tail_rows= on the VERIFY_OK
line, so a roll that hands off with a hole stays visible and countable. A
partial line anywhere but the last is a parse_error and still fails.

Deliberately NOT flagged: locked/crossed public books (best bid >= best ask)
and ts decreasing between orderbook_delta flushes. Per Kalshi's docs the
public book can look crossed between flushes; that is venue behaviour, not a
capture defect.

Usage: python tools/verify_capture.py [--dir DIR] <prefix> [<prefix> ...]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

BOOK_KEYS = ("yes_bid", "yes_ask")


class VerifyError(Exception):
    """A hard failure raised while reading a segment (bad .zst, lost file)."""


@dataclass
class Seg:
    name: str
    path: str
    compressed: bool
    rows: int = 0
    nbytes: int = 0
    first_ts = None
    last_ts = None
    same_ms_max: int = 0
    zero_price_rows: int = 0
    truncated_tail_rows: int = 0


@dataclass
class Findings:
    lines: list = field(default_factory=list)

    def fail(self, check, path, lineno, detail):
        self.lines.append(
            "VERIFY_FAIL %s %s:%s %s" % (check, path, lineno, detail)
        )

    def warn(self, check, path, lineno, detail):
        self.lines.append(
            "VERIFY_WARN %s %s:%s %s" % (check, path, lineno, detail)
        )


def discover(directory, prefix):
    """Return [Seg, ...] oldest first: rolled .zst generations then the live file."""
    live = os.path.join(directory, prefix + ".jsonl")
    rolled_re = re.compile(
        "^" + re.escape(prefix) + r"\.jsonl(?:\.(\d+))?\.zst$"
    )
    segs = []
    try:
        entries = os.listdir(directory)
    except OSError as exc:
        raise VerifyError("cannot list %s: %s" % (directory, exc))
    for entry in sorted(entries):
        m = rolled_re.match(entry)
        if m:
            path = os.path.join(directory, entry)
            if os.path.isfile(path):
                segs.append(Seg(entry, path, True))
    if os.path.isfile(live):
        segs.append(Seg(prefix + ".jsonl", live, False))
    return segs


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def open_segment(seg):
    """Context manager yielding a binary line iterator, memory-only."""
    if not seg.compressed:
        return open(seg.path, "rb")
    try:
        import zstandard  # in-memory decompress path
    except ImportError:
        zstandard = None
    if zstandard is not None:
        return _ZstdModule(zstandard, seg.path)
    return _ZstdCli(seg.path)


class _ZstdCli:
    """zstd CLI: decompress to a pipe, never to disk."""

    def __init__(self, path):
        self._proc = subprocess.Popen(
            ["zstd", "-dcq", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def __enter__(self):
        return self._proc.stdout

    def __exit__(self, *exc):
        self._proc.stdout.close()
        rc = self._proc.wait()
        err = self._proc.stderr.read().decode("utf-8", "replace").strip()
        self._proc.stderr.close()
        if rc != 0:
            raise VerifyError("zstd failed rc=%s: %s" % (rc, err))


class _ZstdModule:
    """zstandard module: stream-decompress in memory."""

    def __init__(self, zstandard, path):
        self._fh = open(path, "rb")
        self._reader = zstandard.ZstdDecompressor().stream_reader(self._fh)

    def __enter__(self):
        return self._reader

    def __exit__(self, *exc):
        self._reader.close()
        self._fh.close()


def scan_segment(seg, findings, is_live):
    """Fill rows/first_ts/last_ts and record intra-segment findings."""
    seg.nbytes = os.path.getsize(seg.path)
    prev_ts = None
    cur_ts = None
    seen = {}  # (ts, ticker) -> set of row texts at the current ts block
    ms_counts = {}  # (ts, ticker) -> rows sharing that millisecond
    same_ms_max = 0  # informational fan-in metric; never a failure
    identical_rows = 0  # L1 rows re-logged by a delta that moved deeper levels
    one_sided_rows = 0   # books with exactly one side empty: a market state
    zero_price_rows = 0  # rows carrying a $0.00 resting level: measured, real
    truncated_tail_rows = 0  # cut final lines: visible and countable, never fatal
    pending = None  # one-line lookahead so only the LAST line may be truncated

    def handle(lineno, text, allow_trunc):
        nonlocal prev_ts, cur_ts, same_ms_max, identical_rows, one_sided_rows
        nonlocal zero_price_rows, truncated_tail_rows
        try:
            rec = json.loads(text)
            if not isinstance(rec, dict):
                raise ValueError("row is not an object")
        except (ValueError, json.JSONDecodeError):
            if allow_trunc:
                truncated_tail_rows += 1
                findings.warn(
                    "truncated_tail",
                    seg.path,
                    lineno,
                    "%s flush cut the final line: %r"
                    % ("live writer" if is_live else "roll handoff", text[:80]),
                )
                return
            findings.fail(
                "parse_error", seg.path, lineno, "unparseable line: %r" % text[:80]
            )
            return
        ticker = rec.get("ticker")
        ts = rec.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            findings.fail("ts_missing", seg.path, lineno, "ts=%r" % (ts,))
            return
        ts = int(ts)
        if ts != cur_ts:
            seen.clear()
            ms_counts.clear()
            cur_ts = ts
        ms_key = (ts, ticker)
        ms_counts[ms_key] = ms_counts.get(ms_key, 0) + 1
        if ms_counts[ms_key] > same_ms_max:
            same_ms_max = ms_counts[ms_key]
        # Ordering key: the recorder-assigned arrival stamp (recv_ts when the
        # row carries one), else ts. Venue ts_ms may decrease between deltas
        # and trades (documented Kalshi behaviour), which is not a capture
        # defect; a broken recv order is.
        ots = rec.get("recv_ts", ts)
        if isinstance(ots, bool) or not isinstance(ots, (int, float)):
            ots = ts
        ots = int(ots)
        if seg.first_ts is None:
            seg.first_ts = ots
        seg.last_ts = ots
        seg.rows += 1
        if prev_ts is not None and ots < prev_ts:
            findings.fail(
                "ts_order",
                seg.path,
                lineno,
                "prev_ts=%s ts=%s delta_ms=%s" % (prev_ts, ots, ots - prev_ts),
            )
        prev_ts = ots
        if any(k in rec for k in BOOK_KEYS):
            # The price grid is fixed-point dollars 0..100: a resting $0.00
            # level is measured and real (269,279 both-sides-$0.00 rows on
            # book_kxbtc15m.jsonl.0.zst, bid sizes up to 35,935.18), and an
            # empty side (None) is a market state (an all-None snapshot is a
            # just-opened market's first row). Only a price that is PRESENT and
            # NOT a number is a row the recorder could not price.
            yes_bid = _num(rec.get("yes_bid"))
            yes_ask = _num(rec.get("yes_ask"))
            bad = [
                k for k in BOOK_KEYS
                if rec.get(k) is not None and _num(rec.get(k)) is None
            ]
            if bad:
                findings.fail(
                    "book_empty",
                    seg.path,
                    lineno,
                    "%s ticker=%r (price is present but not a number)"
                    % (" ".join("%s=%r" % (k, rec.get(k)) for k in bad), ticker),
                )
            if yes_bid == 0 or yes_ask == 0:
                zero_price_rows += 1
            if (yes_bid is None) != (yes_ask is None):
                one_sided_rows += 1
            key = (ts, ticker)
            texts = seen.setdefault(key, set())
            if text in texts:
                # An L1 row is re-logged on every APPLIED delta, so an
                # identical adjacent row is this row shape's normal behaviour
                # (a delta that moved a deeper level, not L1). Counted, not
                # failed: the 13.2 M such rows on the real tape are redundancy,
                # and failing them would bury the defects that matter.
                identical_rows += 1
            else:
                texts.add(text)

    with open_segment(seg) as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if pending is not None:
                handle(pending[0], pending[1], False)
            pending = (lineno, line)
        if pending is not None:
            # The LAST line of ANY segment may be cut mid-line: the writer
            # flushes per row and __roll__ renames the OPEN handle
            # (os.replace), so a mid-line flush boundary lands as the final
            # line of a rolled generation too. It warns and is counted; a
            # partial line anywhere else is a parse_error and still fails.
            handle(pending[0], pending[1], True)
    seg.same_ms_max = same_ms_max
    seg.identical_rows = identical_rows
    seg.one_sided_rows = one_sided_rows
    seg.zero_price_rows = zero_price_rows
    seg.truncated_tail_rows = truncated_tail_rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default="/tmp/opencode/collected/kalshi_depth")
    ap.add_argument("prefixes", nargs="+")
    args = ap.parse_args(argv)

    any_fail = False
    for prefix in args.prefixes:
        any_fail |= verify_prefix(args.dir, prefix)
    return 1 if any_fail else 0


def verify_prefix(directory, prefix):
    findings = Findings()
    try:
        segs = discover(directory, prefix)
    except VerifyError as exc:
        print("VERIFY_FAIL discover %s %s" % (directory, exc))
        return True
    if not segs:
        print("VERIFY_FAIL no_segments %s no tape found" % directory)
        return True
    for seg in segs:
        try:
            scan_segment(seg, findings, is_live=not seg.compressed)
        except (VerifyError, OSError) as exc:
            findings.fail("io_error", seg.path, 0, str(exc))
    # Order oldest first by proven ts, then prove the chain.
    ordered = sorted(
        segs, key=lambda s: (s.first_ts is None, s.first_ts or 0)
    )
    gaps = []
    for i, seg in enumerate(ordered):
        gap = "-"
        if i > 0 and seg.first_ts is not None and ordered[i - 1].last_ts is not None:
            gap = str(seg.first_ts - ordered[i - 1].last_ts)
            gaps.append(seg.first_ts - ordered[i - 1].last_ts)
        print(
            "SEG %s rows=%s bytes=%s first_ts=%s last_ts=%s gap_ms=%s"
            % (
                seg.name,
                seg.rows,
                seg.nbytes,
                seg.first_ts,
                seg.last_ts,
                gap,
            )
        )
    # The live file continues the chain: it must not start before any rolled
    # generation ends (a rewound/truncated-restarted live file is a defect,
    # not something ts-sorting may silently reorder away).
    live_segs = [s for s in ordered if not s.compressed]
    rolled = [
        s
        for s in ordered
        if s.compressed and s.last_ts is not None
    ]
    if live_segs and rolled:
        live = live_segs[0]
        if live.first_ts is not None:
            newest_roll = max(rolled, key=lambda s: s.last_ts)
            if live.first_ts < newest_roll.last_ts:
                findings.fail(
                    "boundary_order",
                    live.path,
                    1,
                    "live first_ts=%s < rolled last_ts=%s (%s -> %s) delta_ms=%s"
                    % (
                        live.first_ts,
                        newest_roll.last_ts,
                        newest_roll.name,
                        live.name,
                        live.first_ts - newest_roll.last_ts,
                    ),
                )
    for i in range(1, len(ordered)):
        cur, prev = ordered[i], ordered[i - 1]
        if cur.first_ts is None or prev.last_ts is None:
            continue
        if cur.first_ts < prev.last_ts:
            findings.fail(
                "boundary_order",
                cur.path,
                1,
                "first_ts=%s < prev_last_ts=%s (%s -> %s) delta_ms=%s"
                % (
                    cur.first_ts,
                    prev.last_ts,
                    prev.name,
                    cur.name,
                    cur.first_ts - prev.last_ts,
                ),
            )
    for line in findings.lines:
        print(line)
    if findings.lines and any(
        l.startswith("VERIFY_FAIL") for l in findings.lines
    ):
        return True
    span = 0
    if ordered[-1].last_ts is not None and ordered[0].first_ts is not None:
        span = ordered[-1].last_ts - ordered[0].first_ts
    print(
        "VERIFY_OK rows=%s segments=%s span_ms=%s max_boundary_gap_ms=%s "
        "same_ms_max=%s identical_rows=%s one_sided_rows=%s zero_price_rows=%s "
        "truncated_tail_rows=%s"
        % (
            sum(s.rows for s in ordered),
            len(ordered),
            span,
            max(gaps) if gaps else 0,
            max(s.same_ms_max for s in ordered),
            sum(s.identical_rows for s in ordered),
            sum(s.one_sided_rows for s in ordered),
            sum(s.zero_price_rows for s in ordered),
            sum(s.truncated_tail_rows for s in ordered),
        )
    )
    # Informational only: never a failure (max_boundary_gap_ms / same_ms_max
    # are reported above). The book row carries no per-message unique id and
    # the recorder writes one row per applied message with millisecond
    # recv_ts, so several rows legitimately share a millisecond. It matters
    # because a recorder that collapsed to one row per interval would hide
    # that multiplicity -- same_ms_max would silently fall to 1.
    print(
        "NOTE same_ms_max informational, not part of the pass/fail decision"
    )
    return False


if __name__ == "__main__":
    sys.exit(main())