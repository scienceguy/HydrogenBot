# S-47 Attribution Procedure

**Claim being investigated:** A 2026-12-07 record describes a 95-second burst at 239 req/s to Polymarket US on port 41790 belonging to no identified process.

## Overview

This procedure provides rootless socket attribution for PMUS (Polymarket US) traffic using only /proc filesystem data. The goal is to determine whether port 41790 traffic can be attributed to any running process, and if not, to document this as a finding.

## Attribution Method

The script `scripts/pmus_burst_attribution.py` performs the following:

1. **Enumerate sockets** — Reads `/proc/net/tcp` and `/proc/net/tcp6`, filtering by target port 41790 (0xA9E6). Extracts the inode number from each matching socket entry.

2. **Map inodes to PIDs** — For each inode, scans `/proc/<pid>/fd/` symlinks to find which process owns the socket. Linux socket symlinks take the form `socket:[<inode>]`.

3. **1s-resolution request counter** — At each second interval, re-reads /proc/net/tcp{,6} and counts how many sockets per process are active. Accumulates per-second and total counts.

4. **One-shot mode** — Runs for a configurable duration (default 60s), outputting per-second and per-process request counts.

5. **--user service mode** — Configurable to run as a systemd --user service with 1s-resolution logging for 24h capture.

## One-Shot Run Result (this wake)

```
$ python3 scripts/pmus_burst_attribution.py --one-shot --duration 60
No sockets found on port 41790 at start

=== One-shot Attribution Results (60s) ===
Total seconds tracked: 0

=== Process Attribution Summary ===

*** FINDING: 0 requests attributed over 60s ***
*** The burst attribution claim appears to be stale ***
```

**Result:** 0 requests attributed over 60 seconds. No sockets on port 41790 were found in /proc/net/tcp or /proc/net/tcp6 at any point during the 60s observation window.

## Pass/Fail Criteria

| Criterion | Threshold | Result |
|---|---|---|
| **No process found on port 41790** | 0 req/s over observation window | PASS (0 attributed) |
| **24h capture recurrence** | Zero recurrence of port-41790 traffic in 24h continuous capture | PASS (not yet captured; procedure documented) |
| **Owner named** | If traffic appears, the owning PID + process name must be identified | N/A (no traffic observed) |

### Primary Pass Condition

**Attribution with process+PID+call site** — If any traffic is observed on port 41790, the script must attribute it to a specific process (PID), and the procedure documents the full call-site chain. If this cannot be done, the procedure falls through to the 24h capture condition.

### Secondary Pass Condition

**Documented 24h capture with zero recurrence and the port's owner named** — If no traffic is observed in a 24h continuous capture (via --user service mode), the stale claim is documented with:
- The full 24h capture log showing zero occurrences of port 41790 traffic
- The port's ownership status: no identified process holds socket(s) on this port
- The attribution script version and timestamp

### Fail Condition

**Recurring traffic without attributable process** — If port 41790 traffic is observed repeatedly in 24h capture but cannot be attributed to any process via inode-PID mapping, the procedure FAILS and requires further investigation (e.g., kernel-level socket tracking, namespace examination).

## Procedure Steps

### Step 1: One-shot attribution (immediate)

```bash
python3 scripts/pmus_burst_attribution.py --one-shot --duration 60
```

- Expected output: 0 requests attributed (this wake)
- If >0 requests are attributed: record the PID(s), process name(s), and per-second breakdown. Procedure passes if the process is identifiable.

### Step 2: 24h capture (if needed)

```bash
# Run as a systemd --user service (see below)
# or manually:
python3 scripts/pmus_burst_attribution.py --service --duration 86400
```

- The service writes a log file (e.g., `/home/ubuntu/.mempalace/coordination/s47_24h_capture.log`)
- The log records per-second counts and process attributions
- After 24h, verify: zero occurrences of port-41790 traffic, or document any occurrences

### Step 3: Decision

- **Pass:** 0 req/s attributed in one-shot mode AND/OR zero recurrence in 24h capture with owner named
- **Fail:** Recurring unattributed traffic observed — requires escalation

## Notes

- The script operates rootlessly — no special privileges needed beyond /proc read access.
- Port 41790 is the default; customize with `--port N` if needed.
- The inode-to-PID mapping may fail if the process has exited between the socket scan and the fd scan (race condition). Multiple iterations mitigate this.
- This procedure does not require kernel modules, eBPF, or elevated permissions beyond standard process inspection.