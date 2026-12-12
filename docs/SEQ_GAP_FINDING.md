# seq_gaps Analysis Finding (CORRECTED)

## Executive Summary

**seq_gaps is a per-connection cumulative counter that survives role changes (standby->primary promotion) and resets only when a process restarts with a fresh WebSocket connection.**

The original analysis erroneously merged heartbeats from two interleaved writers (primary and standby) into a single series, producing a fabricated "oscillating 0->3->0->3" story. In reality, the primary writer's counter is flat at 3 and the standby writer's counter is flat at 0. No alarm is warranted.

**Key correction**: Group heartbeats by `mode=` field before analyzing seq_gaps. The two writers alternate every ~60s with ~24-36s offset, and merging them creates false patterns.

## The Two Writers

The log contains heartbeats from two processes:

| Writer | `mode=` | Count | Recent seq_gaps pattern |
|--------|---------|-------|----------------------|
| Primary | `primary` | ~2351 | Flat at **3** across last 376+ heartbeats |
| Standby | `standby` | ~2158 | Flat at **0** across last 376+ heartbeats |

Each writer has its own independent WebSocket connection. The `mode=` field is the only reliable writer identifier (no `pid=` field exists in heartbeats).

## Corrected Claims (with timestamp evidence)

### Claim 1: seq_gaps is per-connection, surviving role change
- **Original claim**: "seq_gaps is cumulative and resets on process restart"
- **Corrected**: seq_gaps is a PER-CONNECTION counter that survives a ROLE CHANGE (the standby that promoted at 07:11:32Z carried its accumulated value across promotion) and resets only when a process restarts with a fresh connection.
- **Evidence**: The standby that promoted to primary at ts=1797059492402 (PROMOTED standby->primary pid=1445418, 07:11:32Z) carried its accumulated seq_gaps=3 across the promotion. (An earlier draft of this doc cited 1796891160119 as the promotion timestamp; that is the LOG's first line, not the PROMOTED line, and it is ~46 hours earlier. Corrected here.) The counter resets only on a full process restart with a new WS connection.

### Claim 2: seq_gaps=3 transition timing
- **Original claim**: "seq_gaps=3 first appeared AT the restart (07:43:28Z)"
- **Corrected**: The transition to seq_gaps=3 happened at **ms 1797040673740**, which is **5.2 HOURS before** the restart (ts=1797059492402 = 07:11:32Z on Dec 12). It happened on the STANDBY's own connection, not on the post-restart primary's.
- **Evidence**: ts=1797040673740 shows seq_gaps=3 on the standby connection well before the restart event.

### Claim 3: seq_gaps=0 only in standby mode
- **Original claim**: "seq_gaps=0 appears exclusively in standby mode heartbeats"
- **Corrected**: Wrong. The whole-log mode x value pairs are: 1248 standby/1 and 1248 primary/1, 608 primary/0 and 591 standby/0, 376 primary/3 and 314 standby/3, 347 primary/2. The standby DOES hold a connection (refreshes=113, resyncs=2 in the pre-restart standby line) and accumulates its own gaps. seq_gaps=0 appears in both primary (608 heartbeats) and standby (591 heartbeats).
- **Evidence**: Both writers produce seq_gaps=0 heartbeats; primary has 608 such heartbeats, standby has 591.

### Claim 4: First post-restart heartbeat seq_gaps
- **Original claim**: "first heartbeat after the restart = 2"
- **Corrected**: Wrong. The first post-restart primary heartbeat (ts=1797059517214) reads **seq_gaps=3**, which is what the Orchestrator recorded verbatim in ledger section 144 at the time.
- **Evidence**: ts=1797059517214 is the first primary heartbeat after the restart, with seq_gaps=3.

### Claim 5: Alternating 0->3->0->3 pattern
- **Original claim**: "the alternating 0->3->0->3 in the merged series from 1797059553154 onward is a counter oscillating"
- **Corrected**: Wrong. The alternating 0->3->0->3 pattern from ts=1797059553154 onward is the **TWO WRITERS interleaved** (each heartbeats every ~60s, offset by ~24-36s), not a counter oscillating. Merging the two writers is exactly the error that produced the whole wrong story.
- **Evidence**: the two writers do NOT share timestamps - each heartbeats every ~60s, offset by ~24-36s. The merged series therefore reads ...0 at 1797059553154, 3 at 1797059577217, 0 at 1797059613156, 3 at 1797059637218... and looks like an oscillating counter. Per writer the values are flat: standby 0, primary 3.

## Data Series (Writer-Segmented)

### Primary Writer seq_gaps distribution (all heartbeats with mode=primary)

| seq_gaps | Count | Notes |
|----------|-------|-------|
| 0 | 608 | Primary connection startup/transition periods |
| 1 | 1248 | Startup/transition mode; early connection periods |
| 2 | 347 | Pre-restart primary connection (dominant value before restart) |
| 3 | 387 | Post-restart primary connection (dominant value after restart) |

**Primary recent trend**: The primary's counter is **FLAT at 3** across the last 376+ primary heartbeats (through ts=1797063274576). Sequence gaps are NOT recurring and the venue feed is NOT deteriorating.

### Standby Writer seq_gaps distribution (all heartbeats with mode=standby)

| seq_gaps | Count | Notes |
|----------|-------|-------|
| 0 | 591 | Standby with active connection, no gaps detected |
| 1 | 1248 | Standby startup/transition periods |
| 3 | 314 | Standby with gap detection |

**Standby recent trend**: The standby's counter is **FLAT at 0** in recent heartbeats. No alarm warranted.

### Full heartbeat seq_gaps distribution (writer-separated, all 4713 heartbeats)

| seq_gaps | Primary Count | Standby Count |
|----------|--------------|---------------|
| 0 | 608 | 591 |
| 1 | 1248 | 1248 |
| 2 | 347 | 0 |
| 3 | 387 | 314 |

## Correlation Against Restart

The restart at ts=1797059492402 (07:11:32Z on Dec 12, second PROMOTED standby->primary) is the decisive event:

- **Before restart**: The primary connection (the process holding the lock before 1797059492402) accumulated **2** sequence gaps over its lifetime, and its standby twin had already accumulated **3** on its own connection by 1797040673740.
- **At restart**: The standby promoted to primary, establishing a new WebSocket connection.
- **After restart**: The new primary connection accumulated **3** sequence gaps over its remaining lifetime.

The 2->3 step is NOT a promotion-window event, and the original reading of it was wrong. The transition to 3 is at ms 1797040673740, which is 18,818,662 ms = 5.23 HOURS before the restart's PROMOTED line (1797059492402), and it happened on the STANDBY's own connection: a standby holds a connection of its own (the pre-restart standby line reports refreshes=113, resyncs=2) and accumulates its own gaps. The standby that promoted at 07:11:32Z carried that accumulated 3 across the promotion unchanged, and the primary's counter has been FLAT at 3 across the last 376 primary heartbeats since. So the increment pre-dates the restart by 5.2 hours, belongs to the promoted writer's own connection, and has not moved.

The `gaps` field (reconnect holes, measured in ms) correlates with RECONNECT events:
- Each RECONNECT followed by a heartbeat reports the `gap_max_ms` size of the data hole
- The `gaps` count increments by 1 per reconnect hole detected
- Before restart: gaps alternated 1, 40, 2, 41, 3, 42, ... (growing as the connection endured)
- After restart: gaps alternates 0, 41, 2, 42, 3, 43, ... (same pattern, shifted by 1 due to the cumulative counter step)

**Verdict**: seq_gaps is a cumulative counter per WebSocket connection that resets on process restart (or full reconnection). It does NOT reset on individual RECONNECT events.

It does NOT indicate a deteriorating venue feed when flat (as it currently is: primary at 3, standby at 0).

## Monitoring Script: scripts/seq_gap_watch.py (CORRECTED)

The monitoring script must group heartbeats by `mode=` writer before computing increments. Alarming only when ONE writer's seq_gaps increases by more than the threshold within the last N heartbeats OF THAT WRITER.

**Usage**: `./seq_gap_watch.py [--max-increment N] [--window HEARTBEATS] [--interval SECONDS]`

**Default**: alarms if seq_gaps increments by more than 1 in any 10-heartbeat window of a single writer.

**Key fix**: The script now segments heartbeats by `mode=` and checks each writer independently. It does NOT merge primary and standby heartbeats.

## Flip Condition for Alarm

The alarm triggers only when **one writer's seq_gaps increments by more than MAX_INCREMENT within the last WINDOW heartbeats OF THAT WRITER**. Normal operation: seq_gaps stays constant (0, 1, 2, or 3) across heartbeats for each writer, reflecting the cumulative gap count for that writer's current connection.

**Current state**: Primary writer seq_gaps=3 (flat), Standby writer seq_gaps=0 (flat). **No alarm** is warranted.

**Alarm condition** (would fire if, e.g., primary's seq_gaps went from 3 to 5 in the last 10 primary heartbeats, or standby's seq_gaps went from 0 to 2 in the last 10 standby heartbeats):
1. The WebSocket connection for that writer is experiencing frequent sequence gaps
2. That writer's recorder is losing track of the sequence more often
3. A reconnect/resync cycle may be needed for that writer

The baseline threshold should be set to 1 increment per window (default: 10 heartbeats ~ 10 seconds). If seq_gaps increments by 2+ in 10 seconds for a single writer, that's a clear signal of connection instability for that writer.

## Resolution

If seq_gaps increments faster than the threshold for a single writer:
1. Check for RECONNECT lines in the log for that writer - frequent reconnects indicate WS instability
2. Verify gap_max_ms values - large gaps (>10s) suggest network issues
3. Consider a recorder restart for that writer if gaps accumulate to a concerning level
4. Monitor the `gaps` field (reconnect hole count) in parallel - if both seq_gaps and gaps are incrementing for the same writer, the connection is fundamentally unstable