"""pmus_ip_budget_probe.py -- measure the 20 req/s PER-IP public budget that
polymarket.us publishes, across EVERY process on this host.

WHY THIS TOOL EXISTS (research round 40; named signal S-6).

THE VENUE'S OWN DOC (fetched directly, docs.polymarket.us/trader-guide/rate-limits):
"Public (Unauthenticated) Endpoints: Max requests per second: 20 PER IP." The
same doc says GetBBO and GetOrderBook "have SHARED endpoint limits" that apply
BEFORE any per-firm limit. Our bbo calls are UNAUTHENTICATED, so the ceiling is
per-IP and shared by every process on this host.

MEASURED WHY THAT MATTERS (2026-12-06, the live poly unit's own 3h journal):
4,287 HTTP 200 against 2,002 HTTP 429 = 31.8% of this call site's requests
rate-limited, over 469 distinct ladder slugs - while the unit's own token bucket
paces at 5 req/s. A locally-compliant pacer still gets throttled when the
ceiling is per-IP and OTHER PROCESSES consume it: rxscale's docs state the class
exactly ("keyed on the client IP address - never on your API key... Two API
keys calling from the same outbound IP share one budget"), and
arXiv 2510.04516 explains the mechanism ("when independent clients' usage
counts toward a shared quota, server-only controls are inefficient; clients
lack visibility into others' load, causing their retry attempts to potentially
fail").

THE MEASUREMENT, and a contradiction the probe's own first run exposed: the
accepted primitives are per-PROCESS in principle (NetHogs: "it groups bandwidth
by process" from /proc; the level1techs method: "periodically look in
/proc/<PID>/net/dev and store it with a timestamp"), and conntrack-exporter's
caveat is that /proc/net/nf_conntrack counters need sysctl to carry
packets/bytes and do not key on source port. MEASURED ON THIS HOST, and it
refutes the per-process claim for our case: /proc/<pid>/net/dev is
NAMESPACE-WIDE - 50 sampled processes produced four distinct tx/rx values,
identical across unrelated processes. So a byte delta from it CANNOT be
attributed to a process on a shared host, and presenting it per-PID would
fabricate exactly the split S-6 exists to measure.

WHAT THIS PROBE THEREFORE REPORTS:
  * the host-wide byte rate, labelled host-wide (the namespace the counters
    actually describe);
  * the request rate, derived ONLY from local journals our own clients write,
    with its funnel (lines in -> gateway matches) and the log's own time span;
  * the measured req/s and its share of the published per-IP ceiling.
A missing or unreadable log is a DISTINGUISHABLE "unavailable", never a silent
zero - the silent-zero defect class this repo has already paid for four times.

READ-ONLY. It sends nothing and measures what the host already records.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_CEILING = 20.0      # req/s per IP, the venue's published public limit
DEFAULT_WINDOW_S = 10.0

# processes whose outbound traffic to the venue's gateway matters. Anything
# that talks to gateway.polymarket.us consumes the same per-IP budget.
CANDIDATE_PROCS = [
    "poly_us_trader.py",
    "trader.py",
    "poly_us_recorder",
    "kalshi_depth_recorder",
    "pmus",
    "python",
]


def _pids() -> list:
    out = subprocess.run(["ps", "-eo", "pid,comm,args"], capture_output=True,
                         text=True).stdout
    rows = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid, comm, args = parts
        rows.append((pid, comm, args))
    return rows


def candidates() -> list:
    """(pid, label) for every process that could consume the venue budget.

    The label is the script/comm that makes it identifiable, so a report names
    WHAT consumed the budget rather than a bare PID.
    """
    out = []
    for pid, _comm, args in _pids():
        low = args.lower()
        if any(m in low for m in CANDIDATE_PROCS):
            label = args.split()[1] if " " in args else args
            out.append((pid, label[:60]))
    return out


def _net_counters(pid: str) -> tuple:
    """(tx_bytes, rx_bytes) for one PID from /proc/<pid>/net/dev, or None."""
    try:
        data = Path("/proc/%s/net/dev" % pid).read_text()
    except OSError:
        return None
    tx = rx = 0
    for line in data.splitlines()[2:]:
        f = line.split()
        if len(f) < 10:
            continue
        try:
            rx += int(f[1]); tx += int(f[9])
        except ValueError:
            continue
    return tx, rx


def sample(window_s: float) -> dict:
    """The HOST-WIDE byte rate over the window, plus which candidate processes
    exist.

    MEASURED, and the reason this is not per-PID: /proc/<pid>/net/dev is
    namespace-wide (50 processes produced four distinct values, identical
    across unrelated PIDs), so a per-process byte attribution from it would be
    fabricated. The counters describe the network NAMESPACE, and that is what
    they are reported as.
    """
    pids = candidates()
    first = _net_counters(pids[0][0]) if pids else None
    time.sleep(window_s)
    second = _net_counters(pids[0][0]) if pids else None
    host = {}
    if first is not None and second is not None:
        host = {"namespace_tx_bytes_per_s": round(max(0, second[0] - first[0])
                                                  / window_s, 1),
                "namespace_rx_bytes_per_s": round(max(0, second[1] - first[1])
                                                  / window_s, 1),
                "scope": "the whole network namespace, NOT one process"}
    return {"host_wide": host,
            "candidate_pids": [{"pid": p, "label": l} for p, l in pids],
            "candidate_count": len(pids)}


def venue_requests_from_log(path: str) -> dict:
    """Outbound requests to the venue's gateway per second, from a local log.

    Two sources, both funnelled:
      * an application's OWN certified count - the PMUS_CYCLE_REQUESTS lines
        poly_us_trader emits once per cycle (the count it already keeps for
        its per-cycle budget), which is the only per-PROCESS attribution that
        exists on a host whose /proc/<pid>/net/dev counters are namespace-wide;
      * the httpx lines naming gateway.polymarket.us, which count every
        process's calls (a host-wide figure).

    The funnel: lines in -> gateway (or own-count) matches -> requests/s over
    the log's own span. A missing/unreadable log is a DISTINGUISHABLE
    'unavailable', never a silent zero.
    """
    p = Path(path)
    if not p.exists():
        return {"available": False, "why": "%s does not exist" % path}
    try:
        lines = p.read_text(errors="replace").splitlines()
    except OSError as exc:
        return {"available": False, "why": str(exc)[:100]}
    hits = [l for l in lines if "gateway.polymarket.us" in l]
    own = [int(l.split()[-1]) for l in lines
           if l.startswith("PMUS_CYCLE_REQUESTS ") or " PMUS_CYCLE_REQUESTS " in l]
    own_total = sum(own) if own else None
    stamps = []
    import datetime as _dt
    for l in lines:
        parts = l.split(None, 3)
        ts = None
        if parts:
            token = parts[0]
            try:                               # ISO-8601: 2026-12-06T06:16:09.000
                ts = _dt.datetime.fromisoformat(
                    token.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        if ts is None and len(parts) >= 3:      # syslog: Dec 06 06:16:09
            try:
                ts = _dt.datetime.strptime(
                    " ".join(parts[:3]), "%b %d %H:%M:%S"
                ).replace(year=_dt.datetime.now().year).timestamp()
            except ValueError:
                continue
        if ts is not None:
            stamps.append(ts)
    span = (max(stamps) - min(stamps)) if len(stamps) > 1 else 0.0
    # the application's own certified count is preferred: it is this PROCESS's
    # figure, where the gateway-line count is every process's.
    count, basis = (own_total, "app_own_counter") if own_total else (len(hits), "gateway_lines")
    return {"available": True, "lines_in": len(lines),
            "gateway_requests": len(hits),
            "own_cycle_requests": own_total,
            "own_cycles": len(own),
            "basis": basis,
            "log_span_s": round(span, 1),
            "req_per_s": (round(count / span, 3) if span > 0 else None)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--window", type=float, default=DEFAULT_WINDOW_S,
                    help="sampling window in seconds")
    ap.add_argument("--ceiling", type=float, default=DEFAULT_CEILING,
                    help="the per-IP ceiling to compare against (req/s)")
    ap.add_argument("--log", action="append", default=[],
                    help="a local log to count gateway requests from "
                         "(repeatable); omitted means no log-based rate")
    args = ap.parse_args(argv)

    got = sample(args.window)
    logs = {p: venue_requests_from_log(p) for p in args.log}
    rates = [v["req_per_s"] for v in logs.values()
             if v.get("available") and v.get("req_per_s") is not None]
    measured = (sum(rates) / len(rates)) if rates else None
    print(json.dumps({
        "ceiling_per_ip_per_s": args.ceiling,
        "window_s": args.window,
        "host_wide": got["host_wide"],
        "candidate_count": got["candidate_count"],
        "candidates": got["candidate_pids"][:12],
        "logs": logs,
        "measured_req_per_s": measured,
        "share_of_ceiling": (round(measured / args.ceiling, 4)
                             if measured is not None else None),
        "note": "the byte rate is namespace-wide (MEASURED: /proc/<pid>/net/dev "
                "is not per-process), so it cannot attribute per PID; req/s "
                "comes only from the local journals given with --log",
    }, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())