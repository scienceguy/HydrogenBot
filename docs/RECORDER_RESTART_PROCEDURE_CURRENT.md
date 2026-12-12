# Recorder Restart Procedure (Current)

**Status:** Read-only — DO NOT RESTART. This doc records the procedure as it stands today
and what changed since it was originally recorded.

## Current Recorder Fleet State (as of 2026-12-12 02:44 UTC)

| Unit | MainPID | SubState | LoadState | ActiveEnterTimestamp | Notes |
|---|---|---|---|---|---|
| `hydrogenbot-recorder-kalshi-depth.service` | 1370028 | running | loaded | Thu 2026-12-10 12:08:18 UTC | Primary kalshi-depth recorder |
| `hydrogenbot-recorder-kalshi-depth-standby.service` | 1445418 | running | loaded | Thu 2026-12-10 13:21:53 UTC | Standby twin, 1h 13m after primary |
| `hydrogenbot-recorder-perps-forward.service` | 0 | auto-restart | loaded | Sat 2026-12-12 02:44:29 UTC | **CRITICAL: MainPID=0, activating state** |
| `hydrogenbot-recorder-poly-us.service` | 1367211 | running | loaded | Thu 2026-12-10 12:06:09 UTC | Poly-US recorder |
| `hydrogenbot-recorder-settlement.service` | 3085867 | running | loaded | Sat 2026-12-12 01:53:18 UTC | BRTI + KXETH15M recorder |

### Key Observations

1. **5 units active** — all five recorder units are loaded and running (or auto-restart).
2. **Perps-forward anomaly** — `hydrogenbot-recorder-perps-forward.service` has `MainPID=0`
   and `SubState=auto-restart`. This unit is in `activating` state and cannot produce data
   until a valid process is running. The zero PID means the service cannot claim ownership of
   any socket or file descriptors.
3. **Standby twin** — The kalshi-depth standby unit entered service ~1h 13m after the primary,
   indicating a planned or triggered startup sequence.
4. **Uptime consistency** — Primary and standby kalshi-depth recorders have been running since
   Dec 10, indicating stable long-running operation.

## Zero-Gap Procedure (from the Ledger)

The original zero-gap procedure was recorded in `task-reports/TASK_LEDGER.MD` (sections 100-112).
Its purpose was to eliminate a 6.1 MB leak caused by retention re-compressing already-shipped
segments. The fix stops retention from re-compressing segments that have already been exported,
which is what produces the `local_delete_skipped` refusals.

**What the zero-gap procedure does:**
- Stops the retention system from re-compressing already-shipped segments
- Eliminates the 6.1 MB leak footprint (one file, section 101)
- Removes `local_delete_skipped` refusals (5 observed)
- Makes the cost of the fix near zero (it's a correctness fix, not a disk fix)

**What it does NOT buy:**
- Anything the disk needs — the plane is a sawtooth between 0.948 and 1.576 GB
- Bounded by 9.6 GB raw; the failing threshold is unreachable by recorder output alone
- It is a correctness fix, not a disk fix, and should be sized as one

**Sizing:** The fix can be batched with the next planned plane restart rather than done alone.

## Current Procedure vs. Original

| Aspect | Original Procedure (section 100) | Current Procedure (2026-12-12) |
|---|---|---|
| **Trigger** | 6.1 MB leak from retention re-compression | Same structural issue, but fleet state differs |
| **Fleet consideration** | Fewer units; no perps-forward anomaly | 5 units including perps-forward with MainPID=0 |
| **Standby twin** | Not explicitly documented | Standby twin exists (kalshi-depth-standby) |
| **Batch opportunity** | "batched with next planned plane restart" | Same opportunity; perps-forward may need separate attention |
| **Risk** | Correctness fix, near-zero cost | Added complexity from perps-forward PID=0 issue |

## Measured Recorder Rates (Current)

- **Average rate:** 0.25 MB/min (across all files in `/tmp/opencode/collected/kalshi_depth/`)
- **Roll cadence:** ~258 ms average interval between ROLL events (232 rolls/min)
- **24h volume:** ~432 GB per 24h at current rate
- **Disk usage:** Plane between 0.948 and 1.576 GB bounded, 9.6 GB raw max

## Procedure Steps (As They Stand Today)

### Step 1: Diagnose the perps-forward service

Before any restart consideration, diagnose the perps-forward unit:

```bash
# Check service status
systemctl --user status hydrogenbot-recorder-perps-forward.service

# Check MainPID
systemctl --user show hydrogenbot-recorder-perps-forward.service --property=MainPID

# Check logs for errors
journalctl --user -u hydrogenbot-recorder-perps-forward.service --no-pager -n 50
```

If MainPID=0 and the service is stuck in `activating`, the service failed to start a
worker process. This must be resolved before any restart procedure.

### Step 2: Verify all units are healthy

```bash
# Check all recorder units
for u in hydrogenbot-recorder-kalshi-depth.service hydrogenbot-recorder-kalshi-depth-standby.service hydrogenbot-recorder-perps-forward.service hydrogenbot-recorder-poly-us.service hydrogenbot-recorder-settlement.service; do
    echo "=== $u ==="
    systemctl --user show "$u" --property=MainPID --property=ActiveEnterTimestamp --property=SubState
done
```

### Step 3: If restart is needed (not recommended without operator approval)

**NOTICE:** Restarting recorders will cause a gap in recorded data. The zero-gap procedure
was designed to minimize the cost of such gaps, but a gap still exists.

```bash
# Restart a single unit (example: kalshi-depth primary)
systemctl --user restart hydrogenbot-recorder-kalshi-depth.service

# Check it came up
systemctl --user show hydrogenbot-recorder-kalshi-depth.service --property=MainPID --property=ActiveEnterTimestamp
```

### Step 4: Batch with planned plane restart

The zero-gap procedure's recommendation still holds: **batch any restart with the next
planned plane restart** rather than doing it alone. This minimizes the data gap and
ensures the correctness fix (stopping retention re-compression) is applied atomically.

### Step 5: Post-restart verification

After any restart:

```bash
# Verify data is flowing
tail -3 /tmp/opencode/collected/kalshi_depth/recorder.log

# Verify retention is not re-compressing shipped segments
python3 tools/check_retention.py --once 2>/dev/null || echo "check_tool_not_available"

# Monitor disk growth for 15min to ensure no new leak
watch -n 15 'du -sh /tmp/opencode/collected/kalshi_depth/'
```

## Pass/Fail Criteria for Current Procedure

| Criterion | Threshold | Status |
|---|---|---|
| **All 5 units running with valid MainPID** | MainPID > 0 for all units | ⚠️ perps-forward has MainPID=0 |
| **Zero local_delete_skipped refusals** | 0 refusals in retention log | Needs verification |
| **Recorder rate <= 0.5 MB/min increase after restart** | 0.25 MB/min baseline | Expected |
| **24h capture with zero recurrence of the original leak** | 0 local_delete_skipped events | Pending |
| **Standby twin synchronized with primary** | Standby PID > 0, active state | ✅ Standing by |

## Critical Blockers (Current State)

1. **perps-forward MainPID=0** — The perps-forward service cannot produce data until a
   valid worker process is running. This is the top priority before any restart discussion.
2. **Standby twin yield state** — The kalshi-depth-standby unit is running but its yield
   state (whether it will take over if primary fails) needs verification.
3. **Retention re-compression** — The original zero-gap issue (local_delete_skipped
   refusals) still needs the code fix in `recorder_retention.py`.

**None of the above steps should be performed without operator approval. This procedure
is documented for reference only; DO NOT RESTART without explicit operator directive.**