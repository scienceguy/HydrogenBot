#!/usr/bin/env python
"""s12_rejection_funnel.py -- per-class rejection funnel over a unit journal.

SIGNAL S-12 (task-reports/NEXT_SIGNALS.md): "A3 unreadable book" and
"No executable depth" are BOTH feasibility statuses in costante's published
taxonomy ("Non-executable: you cannot trade both sides at that price and
size"), but the tape records only the reason string, never the class, so a
CAPTURE defect (our own read of the book failed) and a VENUE condition (the
book read fine and still cannot be priced) arrive as one number. The published
answer being copied (blackforge.so/how-we-measure) is that every row must say
"in the data itself, which of its measurements to trust... a bitmask, the names
of the bits that are set", and the cleaning rule is "quarantine rather than
silently drop" / "impute + flag, never bare fillna(0)".

WHAT THIS MEASURES, per journal file given on the command line (READ ONLY -
the file is opened for reading and never written, truncated or moved):

    rows in               journal cycles ("PolyUS Cycle: ... Tradable
                          Brackets: N"), with admitted_brackets = sum of N
    rows rejected by class every rejection reason string, one class each,
                          never merged
    rows rejected in total the sum over classes, printed as its own line and
                          never attributed to a single class

The two feasibility classes are reported separately AND, for
book_unreadable_maker, split by what the tape can prove about the READ that
preceded the rejection: the httpx ".../bbo" poll for the SAME slug within
PAIR_WINDOW_MS. That split is the whole point of the signal - a 200 read means
the book arrived and no maker price existed (venue condition: crossed book, or
a spread narrower than two ticks so bid+1tick > ask-1tick), while a 429 means
our own poll was refused (capture defect). A pairing is only claimed when the
poll is inside the window; outside it the row is no_recent_read, NOT guessed.

THE GUARD: every bucket carries a band. n < MIN_N is band=too_few_rows
(labelled "too_few_rows") and is never called significant; the guard is printed
on the bucket itself, so a small class cannot be silently dropped and cannot be
silently promoted.

Usage (read-only; a --unit run shells out to journalctl, which is also read-only):
    python tools/s12_rejection_funnel.py FILE [FILE ...]
    python tools/s12_rejection_funnel.py --unit hydrogenbot-poly-us-dry.service \
        --since '-6 hours'
    python tools/s12_rejection_funnel.py FILE --json

Exit: 0 always on a successful scan. FUNNEL_EMPTY and a non-zero exit when
zero cycles and zero rejections are found, so an unparseable tape is never a
silent pass.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

MIN_N = 30
PAIR_WINDOW_MS = 2000.0

# Cycle marker: the unit's own per-cycle summary line.
CYCLE_RE = re.compile(r"PolyUS Cycle:.*Tradable Brackets:\s*(\d+)")

# The venue read, as httpx logs it. Group 2 is the status code.
BBO_RE = re.compile(
    r"HTTP Request: GET (\S+)/bbo \"HTTP/1\.1 (\d+)")

# One rejection class per recorded reason string. The recorded separators are
# NOT uniform: "A3 unreadable book" and "A2 edge check failed" use an em dash
# before "skipping" while "No executable depth" uses a plain hyphen, so every
# separator below accepts either. \u2014 keeps this source file pure ASCII while
# still matching the bytes the unit actually wrote.
DASH = r"[-\u2014]"

# One rejection class per recorded reason string. Order is the report order.
CLASS_PATTERNS = [
    ("book_unreadable_maker",
     re.compile(r"poly_us_trader %s A3 unreadable book for (\S+) (yes|no)"
                r" %s skipping paper maker order" % (DASH, DASH))),
    ("book_unreadable_generic",
     re.compile(r"poly_us_trader %s A2 unreadable book for (\S+) (yes|no)"
                r" %s skipping trade" % (DASH, DASH))),
    ("edge_check_at_fill_price",
     re.compile(r"poly_us_trader %s A2 edge check failed at fill price"
                r".* %s skipping (\S+)" % (DASH, DASH))),
    # NOTE: this reason string uses a PLAIN hyphen before "skipping", the only
    # class that does; DASH above accepts both separators either way.
    ("no_executable_depth",
     re.compile(r"poly_us_trader %s No executable depth for (\S+)"
                r" %s skipping entry" % (DASH, DASH))),
]

# Rejections that are neither of the two feasibility classes under test. They
# are counted so the funnel's total is honest, but they are never used to
# answer "which class dominates".
OTHER_REJECTION_RE = [
    ("unknown_poly_asset",
     re.compile(r"poly_us_trader %s Unknown Poly asset for (\S+)" % DASH)),
    ("shared_exposure_unavailable",
     re.compile(r"Shared exposure API unavailable for (\S+)")),
    ("exposure_db_failed",
     re.compile(r"Reservation lookup failed for (\S+)")),
    ("budget_or_cash_blocked",
     re.compile(r"poly_us_trader %s (?:cost above|cash below|budget)" % DASH)),
]

# Paper orders actually recorded (the funnel's last row). A filled paper order
# in this unit logs an order record; a skip never does.
ORDER_RE = re.compile(
    r"poly_us_trader %s (?:PAPER ORDER|paper order|order filled|filled paper)"
    % DASH)

# Machine timestamp: "2026-12-06 05:47:37,514" inside a journalctl line.
TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")

TS_FORMATS = ("%Y-%m-%d %H:%M:%S,%f", "%Y-%m-%dT%H:%M:%S.%f",
              "%Y-%m-%d %H:%M:%S.%f")


def _parse_ts(text):
    """Epoch ms for a machine timestamp, or None when absent/unparseable."""
    import datetime

    for fmt in TS_FORMATS:
        try:
            return datetime.datetime.strptime(text, fmt).timestamp() * 1000.0
        except ValueError:
            continue
    return None


def _slug_from_url(url):
    """'/v1/markets/<slug>/bbo' -> '<slug>'. Unparseable stays as given."""
    tail = url.rsplit("/", 1)[-1]
    return tail or url


def scan(lines):
    """Scan journal lines -> funnel dict. Pure: no file is opened here."""
    import datetime  # noqa: F401  (kept local; only _parse_ts needs it)

    cycles = 0
    admitted_brackets = 0
    orders = 0
    classes = {}
    # slug -> (epoch_ms, status) of the most recent /bbo poll for that slug.
    last_poll = {}

    for lineno, raw in enumerate(lines, start=1):
        line = raw.rstrip("\n")

        m = BBO_RE.search(line)
        if m:
            ts = _parse_ts((TS_RE.search(line).group(1)
                            if TS_RE.search(line) else ""))
            last_poll[_slug_from_url(m.group(1))] = (ts, m.group(2))
            continue

        m = CYCLE_RE.search(line)
        if m:
            cycles += 1
            admitted_brackets += int(m.group(1))
            continue

        if ORDER_RE.search(line):
            orders += 1
            continue

        hit = None
        for name, pat in CLASS_PATTERNS:
            mm = pat.search(line)
            if mm:
                hit = (name, mm)
                break
        if hit is None:
            for name, pat in OTHER_REJECTION_RE:
                if pat.search(line):
                    classes.setdefault(name, {"n": 0, "first_line": lineno})
                    classes[name]["n"] += 1
                    break
            continue

        name, mm = hit
        rec = classes.setdefault(name, {"n": 0, "first_line": lineno,
                                        "sub": {}})
        rec["n"] += 1

        # Evidence pairing: which read immediately preceded THIS rejection.
        slug = mm.group(1)
        now = _parse_ts((TS_RE.search(line).group(1)
                         if TS_RE.search(line) else ""))
        poll = last_poll.get(slug)
        if poll is None or poll[0] is None or now is None:
            sub = "no_recent_read"
        elif (now - poll[0]) > PAIR_WINDOW_MS:
            sub = "no_recent_read"
        else:
            sub = "read_%s" % poll[1]
        rec["sub"][sub] = rec["sub"].get(sub, 0) + 1

    rejected_in_total = sum(c["n"] for c in classes.values())
    return {
        "rows_in_cycles": cycles,
        "admitted_brackets": admitted_brackets,
        "orders_recorded": orders,
        "classes": classes,
        "rejected_in_total": rejected_in_total,
        "min_n": MIN_N,
        "pair_window_ms": PAIR_WINDOW_MS,
    }


def _band(n):
    return "significant" if n >= MIN_N else "too_few_rows"


def format_funnel(f, source):
    """Human-readable funnel. Every bucket prints its band."""
    out = []
    out.append("FUNNEL_SOURCE %s" % source)
    out.append("rows_in_cycles=%d admitted_brackets=%d orders_recorded=%d"
               % (f["rows_in_cycles"], f["admitted_brackets"],
                  f["orders_recorded"]))
    out.append("rows_rejected_in_total=%d across %d classes"
               % (f["rejected_in_total"], len(f["classes"])))
    if not f["classes"]:
        out.append("FUNNEL_EMPTY no rejection classes found in %s" % source)
        return "\n".join(out)
    for name in sorted(f["classes"], key=lambda k: -f["classes"][k]["n"]):
        c = f["classes"][name]
        out.append("class=%s n=%d band=%s" % (name, c["n"], _band(c["n"])))
        for sub in sorted(c.get("sub", {}), key=lambda s: -c["sub"][s]):
            sn = c["sub"][sub]
            out.append("    sub=%s n=%d band=%s" % (sub, sn, _band(sn)))
    out.append("legend band=significant means n>=%d; band=too_few_rows means "
               "n<%d and is NOT a finding" % (MIN_N, MIN_N))
    return "\n".join(out)


def _read_lines(paths):
    """Yield lines from every path. Read-only: 'r' only, never 'a'/'w'."""
    for p in paths:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line


def _journalctl_lines(unit, since):
    cmd = ["journalctl", "-u", unit, "--no-pager"]
    if since:
        cmd += ["--since", since]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              check=False)
    except FileNotFoundError:
        sys.exit("journalctl not found; pass a journal FILE instead")
    if proc.returncode != 0:
        sys.exit("journalctl failed (%d): %s"
                 % (proc.returncode, proc.stderr.strip()))
    return proc.stdout.splitlines(keepends=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="*", help="journal/log files (read-only)")
    ap.add_argument("--unit", default=None,
                    help="systemd unit; runs journalctl (read-only)")
    ap.add_argument("--since", default=None,
                    help="journalctl --since window (e.g. '-6 hours')")
    ap.add_argument("--json", action="store_true",
                    help="emit the funnel as JSON instead of text")
    args = ap.parse_args(argv)

    if args.unit and args.files:
        sys.exit("give either files or --unit, not both")
    if args.unit:
        source = "journalctl:%s%s" % (args.unit,
                                      (" since=%s" % args.since) if args.since
                                      else "")
        lines = _journalctl_lines(args.unit, args.since)
    elif args.files:
        source = " ".join(os.path.abspath(p) for p in args.files)
        for p in args.files:
            if not os.path.isfile(p):
                sys.exit("not a file: %s" % p)
        lines = list(_read_lines(args.files))
    else:
        sys.exit("no tape: pass FILE(s) or --unit")

    funnel = scan(lines)

    if args.json:
        payload = dict(funnel)
        payload["source"] = source
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_funnel(funnel, source))

    if funnel["rows_in_cycles"] == 0 and funnel["rejected_in_total"] == 0:
        sys.exit(2)
    return 0


if __name__ == "__main__":
    sys.exit(main())