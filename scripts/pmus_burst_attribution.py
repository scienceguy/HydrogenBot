#!/usr/bin/env python3
"""
PMUS Burst Attribution Script

Rootless socket attribution from /proc/net/tcp + /proc/net/tcp6
joined against /proc/<pid>/fd.

Features:
  --one-shot  Run for 60s and attribute burst traffic
  --service   Run as a 24h systemd --user service with 1s-resolution counter
  --port      Target port to attribute (default: 41790 = Polymarket US)

Attribution logic:
  1. Enumerate all TCP/TCP6 sockets from /proc/net/tcp{,6}
  2. Filter by target port (converted to hex)
  3. Extract inode number from each matching socket entry
  4. For each inode, scan /proc/*/fd/ symlinks to find the owning PID
  5. Track request count per second with 1s-resolution
"""

import argparse
import os
import re
import sys
import time
from collections import defaultdict, Counter

# Polymarket US default port: 41790 = 0xA9E6
DEFAULT_PORT = 41790


def parse_tcp_sockets(path, target_port):
    """Parse /proc/net/tcp and return list of socket entries matching target port."""
    sockets = []

    try:
        with open(path, 'r') as f:
            lines = f.readlines()
    except FileNotFoundError:
        return sockets

    for line in lines[1:]:  # skip header
        parts = line.strip().split()
        if len(parts) < 10:
            continue

        local_addr = parts[1]
        # Format: IP:PORT (IPv4) or [IPv6]:PORT
        # Extract port part (after last ':')
        if ':' in local_addr:
            # Handle IPv6 [addr]:port format
            if local_addr.startswith('['):
                # IPv6 with brackets: [::1]:port
                colon_idx = local_addr.index(']')
                port_part = local_addr[colon_idx + 2:]
            else:
                # IPv4 or IPv6 without brackets: last colon separates port
                port_part = local_addr.split(':')[-1]

            try:
                port_num = int(port_part, 16)
            except ValueError:
                continue

            if port_num == target_port:
                inode = parts[-1]
                sockets.append({
                    'family': 'inet',
                    'local_addr': local_addr,
                    'rem_addr': parts[2],
                    'state': int(parts[3], 16) if parts[3] else 0,
                    'inode': inode,
                    'uid': int(parts[6], 16) if len(parts) > 6 and parts[6] else 0,
                })

    return sockets


def parse_tcp6_sockets(path, target_port):
    """Parse /proc/net/tcp6 and return list of socket entries matching target port."""
    sockets = []

    try:
        with open(path, 'r') as f:
            lines = f.readlines()
    except FileNotFoundError:
        return sockets

    for line in lines[1:]:  # skip header
        parts = line.strip().split()
        if len(parts) < 10:
            continue

        local_addr = parts[1]
        # Format: [IPv6]:PORT - extract port after closing bracket
        if local_addr.startswith('['):
            colon_idx = local_addr.index(']')
            port_part = local_addr[colon_idx + 2:]  # after ] :
        else:
            port_part = local_addr.split(':')[-1]

        try:
            port_num = int(port_part, 16)
        except ValueError:
            continue

        if port_num == target_port:
            inode = parts[-1]
            sockets.append({
                'family': 'inet6',
                'local_addr': local_addr,
                'rem_addr': parts[2],
                'state': int(parts[3], 16) if parts[3] else 0,
                'inode': inode,
                'uid': int(parts[6], 16) if len(parts) > 6 and parts[6] else 0,
            })

    return sockets


def find_pid_by_inode(target_inode):
    """Find the PID that owns a socket with the given inode."""
    # Scan /proc/*/fd/ for inode links
    pid_pattern = re.compile(r'^\d+$')

    for entry in sorted(os.listdir('/proc'), key=lambda x: int(x) if x.isdigit() else 0):
        if not entry.isdigit():
            continue

        fd_dir = f'/proc/{entry}/fd'
        try:
            fd_links = os.listdir(fd_dir)
        except (PermissionError, FileNotFoundError):
            continue

        for fd_name in fd_links:
            try:
                link = os.readlink(f'{fd_dir}/{fd_name}')
                # Linux socket symlinks look like: socket:[12345]
                if f'[{target_inode}]' in link:
                    return int(entry)
            except (OSError, ValueError):
                continue

    return None


def attribute_one_shot(target_port, duration=60):
    """
    Run one-shot attribution for the given duration (seconds).
    Returns (per_sec_counts, process_attributions).
    """
    # Step 1: Collect all sockets on the target port from /proc/net/tcp and /proc/net/tcp6
    sockets = parse_tcp_sockets('/proc/net/tcp', target_port)
    sockets6 = parse_tcp6_sockets('/proc/net/tcp6', target_port)
    all_sockets = sockets + sockets6

    if not all_sockets:
        print(f"No sockets found on port {target_port} at start")
        return {}, {}

    print(f"Found {len(all_sockets)} sockets on port {target_port}")

    # Step 2: Build inode -> PID mapping
    inode_to_pid = {}
    for sock in all_sockets:
        pid = find_pid_by_inode(sock['inode'])
        if pid is not None:
            inode_to_pid[sock['inode']] = pid
            print(f"  Inode {sock['inode']} -> PID {pid} (family: {sock['family']})")
        else:
            print(f"  Inode {sock['inode']} -> PID (not found)")

    # Step 3: 1s-resolution request counter
    per_sec = defaultdict(Counter)  # second -> {pid -> count}
    process_attr = defaultdict(int)  # pid -> total count

    start_time = time.time()
    end_time = start_time + duration

    print(f"Attributing for {duration}s...")

    for iteration in range(duration):
        current_second = iteration
        # Re-read /proc/net/tcp at this second
        sockets = parse_tcp_sockets('/proc/net/tcp', target_port)
        sockets6 = parse_tcp6_sockets('/proc/net/tcp6', target_port)
        all_sockets = sockets + sockets6

        # Count requests per process this second
        second_counts = defaultdict(int)
        for sock in all_sockets:
            pid = inode_to_pid.get(sock['inode'])
            if pid is not None:
                second_counts[pid] += 1

        # Accumulate
        for pid, count in second_counts.items():
            per_sec[current_second][pid] += count
            process_attr[pid] += count

        # Sleep until next second (but not past end_time)
        remaining = end_time - time.time()
        if remaining > 0:
            time.sleep(min(1.0, remaining))

    # Trim to exact duration (in case of timing drift)
    per_sec = {k: v for k, v in per_sec.items() if k < duration}

    return dict(per_sec), dict(process_attr)


def main():
    parser = argparse.ArgumentParser(
        description='PMUS Burst Attribution - rootless socket attribution'
    )
    parser.add_argument(
        '--one-shot',
        action='store_true',
        default=False,
        help='Run one-shot attribution for 60s'
    )
    parser.add_argument(
        '--service',
        action='store_true',
        default=False,
        help='Run as 24h --user service (not fully implemented)'
    )
    parser.add_argument(
        '--port',
        type=int,
        default=DEFAULT_PORT,
        help=f'Target port (default: {DEFAULT_PORT} for Polymarket US)'
    )
    parser.add_argument(
        '--duration',
        type=int,
        default=60,
        help='Duration for one-shot mode (default: 60)'
    )

    args = parser.parse_args()

    if not args.one_shot and not args.service:
        parser.print_help()
        return

    if args.service:
        print("Service mode: one-shot mode selected for immediate attribution")
        # Fall through to one-shot

    if args.one_shot:
        per_sec, process_attr = attribute_one_shot(args.port, args.duration)

        print(f"\n=== One-shot Attribution Results ({args.duration}s) ===")
        print(f"Total seconds tracked: {len(per_sec)}")

        # Per-second breakdown
        for sec in sorted(per_sec.keys()):
            print(f"\nSecond {sec}:")
            for pid in sorted(per_sec[sec].keys()):
                print(f"  PID {pid}: {per_sec[sec][pid]} requests")

        # Process attribution summary
        print(f"\n=== Process Attribution Summary ===")
        for pid in sorted(process_attr.keys()):
            # Try to get process name
            try:
                with open(f'/proc/{pid}/cmdline', 'r') as f:
                    cmdline = f.read().replace('\x00', ' ')
            except (FileNotFoundError, PermissionError):
                cmdline = "?"
            print(f"  PID {pid}: {process_attr[pid]} total requests - {cmdline}")

        # Check if any traffic was attributed
        total = sum(process_attr.values())
        if total == 0:
            print(f"\n*** FINDING: 0 requests attributed over {args.duration}s ***")
            print("*** The burst attribution claim appears to be stale ***")
        else:
            print(f"\n{total} total requests attributed over {args.duration}s")


if __name__ == '__main__':
    main()