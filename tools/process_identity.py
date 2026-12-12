#!/usr/bin/env python3
"""
Process identity lookup - who holds a given file path, port, or systemd unit.

Usage:
    python3 tools/process_identity.py --path <file> [--port NNN] [--unit NAME]

Exactly one of --path, --port, --unit must be given.

Results (printed to stdout, one line per finding):
  path:  <file>  pid:<pid>  uid:<uid>  user:<username>  cmdline:"<full cmdline>"  started:<ISO-started>
  port:  <NNN>    pid:<pid>  uid:<uid>  user:<username>  cmdline:"<full cmdline>"  started:<ISO-started>
  unit:  <NAME>   pid:<pid>  uid:<uid>  user:<username>  cmdline:"<full cmdline>"  started:<ISO-started>

Exit codes:
  0  - holder found and printed
  1  - no holder found (the reported PID/cmdline/start-time combo is absent;
       this is a finding, not a crash)

The claim that a process or unit holds, writes, or owns something carries the
PID, the cmdline and the start time, or it is a hypothesis rather than a
finding.  Without those three pieces of evidence, the claim is unverified.
"""

import argparse
import os
import re
import sys
import subprocess
from datetime import datetime, timezone


def read_cmdline(pid):
    """Read the cmdline from /proc/<pid>/cmdline."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except (OSError, FileNotFoundError):
        return ""


def get_start_time(pid):
    """Get the process start time in ISO format from /proc/<pid>/stat.

    Index 21 of /proc/<pid>/stat is starttime in clock ticks since boot.
    We combine that with /proc/uptime to get an absolute start epoch.
    """
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            stat = f.read()
        parts = stat.split(" ")
        if len(parts) >= 22:
            tick = os.sysconf("SC_CLK_TCK") or 100
            start_ticks = int(parts[21])
            start_secs = start_ticks / tick  # seconds since boot
            with open("/proc/uptime", "r") as f:
                uptime = float(f.read().split()[0])
            # boot_time is epoch seconds; process_start = boot + start_secs
            boot_epoch = datetime.now(timezone.utc).timestamp() - uptime
            start_epoch = boot_epoch + start_secs
            return datetime.fromtimestamp(start_epoch, tz=timezone.utc).isoformat()
    except (OSError, ValueError, IndexError):
        pass
    return ""


def get_uid(pid):
    """Get the effective UID of the process from /proc/<pid>/status."""
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if line.startswith("Uid:"):
                    nums = line.strip().split()
                    if len(nums) >= 2:
                        return nums[1]
    except OSError:
        pass
    return ""


def get_username(uid):
    """Get the username from UID."""
    import pwd
    try:
        return pwd.getpwuid(int(uid)).pw_name
    except (ValueError, KeyError):
        return uid


def find_holder_by_path(path):
    """Find which process holds the given file path.

    Uses lsof first (better permissions), then falls back to /proc/<pid>/fd/ scanning.
    Returns (pid, cmdline, start_time, uid, username) or None.
    """
    # Try lsof first
    try:
        result = subprocess.run(
            ["lsof", path],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            lines = result.stdout.strip().split("\n")
            for line in lines:
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        pid = int(parts[1])
                        cmdline = read_cmdline(pid)
                        start_time = get_start_time(pid)
                        uid = get_uid(pid)
                        username = get_username(uid)
                        return pid, cmdline, start_time, uid, username
                    except (ValueError, IndexError):
                        pass
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass

    # Try fuser
    try:
        result = subprocess.run(
            ["fuser", path],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            pids = result.stdout.strip().split()
            pid = int(pids[0])
            cmdline = read_cmdline(pid)
            start_time = get_start_time(pid)
            uid = get_uid(pid)
            username = get_username(uid)
            return pid, cmdline, start_time, uid, username
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass

    # Fallback: scan /proc/<pid>/fd/ (requires appropriate permissions)
    try:
        st = os.stat(path)
        target_dev = st.st_dev
        target_ino = st.st_ino
    except OSError:
        return None

    for pid_dir in sorted(os.listdir("/proc"), key=lambda x: int(x) if x.isdigit() else 0):
        if not pid_dir.isdigit():
            continue
        pid = int(pid_dir)
        fd_dir = f"/proc/{pid}/fd"
        try:
            fd_entries = os.listdir(fd_dir)
        except (PermissionError, OSError):
            continue

        for fd_name in fd_entries:
            try:
                link = os.readlink(f"/proc/{pid}/fd/{fd_name}")
                if link.startswith("pipe:") or link.startswith("socket:"):
                    continue
                try:
                    full_path = f"/proc/{pid}/fd/{fd_name}"
                    s = os.stat(full_path)
                    if s.st_dev == target_dev and s.st_ino == target_ino:
                        cmdline = read_cmdline(pid)
                        start_time = get_start_time(pid)
                        uid = get_uid(pid)
                        username = get_username(uid)
                        return pid, cmdline, start_time, uid, username
                except OSError:
                    pass
            except OSError:
                continue
    return None


def find_holder_by_port(port):
    """Find which process holds the given TCP port using fuser."""
    try:
        result = subprocess.run(
            ["fuser", f"{port}/tcp"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            pids = result.stdout.strip().split()
            pid = int(pids[0])
            cmdline = read_cmdline(pid)
            start_time = get_start_time(pid)
            uid = get_uid(pid)
            username = get_username(uid)
            return pid, cmdline, start_time, uid, username
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass
    return None


def find_holder_by_unit(unit_name):
    """Find which process holds the given systemd unit."""
    try:
        result = subprocess.run(
            ["systemctl", "show", unit_name, "--property=MainPID"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            match = re.search(r"MainPID=(\d+)", result.stdout)
            if match:
                pid = int(match.group(1))
                cmdline = read_cmdline(pid)
                start_time = get_start_time(pid)
                uid = get_uid(pid)
                username = get_username(uid)
                return pid, cmdline, start_time, uid, username
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass
    return None


def main():
    # THE RULE THIS TOOL ENFORCES: a claim that a process or unit holds, writes, or
    # owns something carries the PID, the cmdline and the start time, or it is a
    # hypothesis rather than a finding. Read the negative result accordingly.
    parser = argparse.ArgumentParser(
        description="Report who holds a given file path, port, or systemd unit."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--path", help="File path to check")
    group.add_argument("--port", type=int, help="TCP port to check")
    group.add_argument("--unit", help="Systemd unit name to check")

    args = parser.parse_args()

    if args.path:
        result = find_holder_by_path(args.path)
        if result is None:
            print(f"No process holds path: {args.path} -- NOTE: this is an "
                  f"INSTANTANEOUS fd snapshot. A file written per-operation (SQLite "
                  f"connections opened per query) shows no holder at most instants, "
                  f"so a negative here is NOT evidence that no process uses the file. "
                  f"Re-sample across a window, or attribute via --unit/--port.",
                  file=sys.stderr)
            sys.exit(1)
        pid, cmdline, start_time, uid, username = result
        print(f"path: {args.path} pid:{pid} uid:{uid} user:{username} cmdline:\"{cmdline}\" started:{start_time}")

    elif args.port:
        result = find_holder_by_port(args.port)
        if result is None:
            print(f"No process holds port: {args.port}", file=sys.stderr)
            sys.exit(1)
        pid, cmdline, start_time, uid, username = result
        print(f"port: {args.port} pid:{pid} uid:{uid} user:{username} cmdline:\"{cmdline}\" started:{start_time}")

    elif args.unit:
        result = find_holder_by_unit(args.unit)
        if result is None:
            print(f"No process holds unit: {args.unit}", file=sys.stderr)
            sys.exit(1)
        pid, cmdline, start_time, uid, username = result
        print(f"unit: {args.unit} pid:{pid} uid:{uid} user:{username} cmdline:\"{cmdline}\" started:{start_time}")


if __name__ == "__main__":
    main()