#!/usr/bin/env python3
"""pmus_per_process_budget - the PER-PROCESS share of the venue's per-IP request
budget (S-6's remaining half).

WHY THIS EXISTS. The venue publishes "Public (Unauthenticated) Endpoints: Max
requests per second: 20 PER IP". Our bbo calls are unauthenticated, so that
ceiling is shared by every process on this host - the poly unit, the kalshi
trader, the poly and kalshi recorders, and any other client. 9fef9a3 measured the
poly unit ALONE at 0.578 req/s = 2.89% of the ceiling and, more importantly,
PROVED that /proc/<pid>/net/dev is NAMESPACE-wide rather than per-process - so the
per-process share could not be read from it. This tool reads the share from
/proc/net/tcp instead, which IS the namespace-wide socket table, and attributes
each socket to a PID by inode via /proc/<pid>/fd.

WHAT IT MEASURES, AND WHAT IT DOES NOT - stated up front because the difference is
the whole honesty of the number: it counts ESTABLISHED connections to the venue,
per owning PID, at 1s resolution. A CONNECTION is the floor of a request, not a
count of one: HTTP keep-alive lets many requests share one connection, so this is
a LOWER BOUND on per-process request volume and cannot by itself show anyone
approaching 20 req/s. What it CAN show, and what S-6 actually asked for, is WHICH
processes hold venue connections at all - i.e. whether the per-IP budget is
contended by connection fan-out, and by whom. The request-rate figure itself
remains the unit journal's to report.

Read-only: it reads /proc and resolves DNS. No packets are sent, no service is
touched, and no connection is opened.

Exit 0 always; the observation is the product.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import socket
import struct
import sys
import time

DEFAULT_HOSTS = ("gateway.polymarket.us", "api.polymarket.us",
                 "clob.polymarket.us")


def _resolve(hosts):
    out = set()
    for h in hosts:
        try:
            for fam, _, _, _, sa in socket.getaddrinfo(h, 443):
                if fam == socket.AF_INET:
                    out.add(sa[0])
        except Exception:
            pass
    return out


def _inode_owners():
    """socket inode -> pid, from /proc/<pid>/fd. A root-only or gone process is
    skipped rather than reported as unattributed-by-error, and an inode with no
    owner is reported as unattributed rather than dropped."""
    owners = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        d = "/proc/%s/fd" % pid
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for fd in entries:
            try:
                tgt = os.readlink(os.path.join(d, fd))
            except OSError:
                continue
            if tgt.startswith("socket:["):
                owners[tgt[8:-1]] = pid
    return owners


def _pid_label(pid):
    if pid is None:
        return "unattributed"
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as fh:
            cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "ignore").strip()
        return "%s (%s)" % (pid, cmd[:60] or "?")
    except OSError:
        return "%s (gone)" % pid


def _read_tcp_lines():
    """/proc/net/tcp's rows, or [] if it cannot be read. A separate function so a
    test can supply a synthetic table instead of mocking builtins.open - which
    would also have swallowed the /proc/<pid>/fd reads the attribution needs."""
    try:
        return open("/proc/net/tcp").read().splitlines()[1:]
    except OSError:
        return []


def sample(venue_v4):
    """One 1s-resolution observation: established venue sockets per owner."""
    rows = collections.Counter()
    lines = _read_tcp_lines()
    owners = _inode_owners()
    for line in lines:
        f = line.split()
        if len(f) < 10:
            continue
        rem, st, inode = f[2], f[3], f[9]
        try:
            bip = socket.inet_ntoa(struct.pack("<I", int(rem.split(":")[0], 16)))
        except ValueError:
            continue
        if bip not in venue_v4 or st != "01":  # ESTABLISHED only
            continue
        rows[owners.get(inode)] += 1
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--hosts", nargs="*", default=list(DEFAULT_HOSTS))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    v4 = _resolve(args.hosts)
    if not v4:
        print("REFUSING: no venue IPv4 address resolved from %s - an empty "
              "observation is not a zero" % (args.hosts,), file=sys.stderr)
        return 3

    peak = collections.Counter()
    seen = collections.Counter()
    end = time.time() + args.seconds
    samples = 0
    while time.time() < end:
        rows = sample(v4)
        for k, v in rows.items():
            seen[k] += v
            peak[k] = max(peak[k], v)
        samples += 1
        time.sleep(args.interval)

    if args.json:
        print(json.dumps({"ceiling_req_s_per_ip": 20,
                          "what_this_counts": "ESTABLISHED venue sockets per PID",
                          "what_it_does_not": "requests per second (keep-alive "
                                              "means many requests share a socket)",
                          "samples": samples,
                          "peak": {_pid_label(k): v for k, v in peak.items()},
                          "total": {_pid_label(k): v for k, v in seen.items()}},
                         indent=1))
        return 0
    print("ceiling: 20 req/s PER IP (the venue's published public-endpoint limit)")
    print("what this counts: ESTABLISHED venue sockets per PID - the floor of a "
          "request, not a count of one")
    print("samples: %d over %.1fs at %.1fs resolution" % (samples, args.seconds,
                                                          args.interval))
    print("PEAK concurrent venue sockets per process:")
    for k, v in sorted(peak.items(), key=lambda kv: -kv[1]):
        print("  %-70s %d" % (_pid_label(k), v))
    print("TOTAL (socket-observations, so a persistent socket counts once per "
          "sample) per process:")
    for k, v in sorted(seen.items(), key=lambda kv: -kv[1]):
        print("  %-70s %d" % (_pid_label(k), v))
    return 0


if __name__ == "__main__":
    sys.exit(main())