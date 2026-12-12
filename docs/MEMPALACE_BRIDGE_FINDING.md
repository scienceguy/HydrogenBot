# MemPalace Bridge Offline/Queue Finding (S-41d)

**Source:** `mempalace_bridge.py` - read and analyzed for offline/write behavior.

## Finding: Bridge writes offline/queues when hub is unreachable

The MemPalace bridge **does** write offline and queue writes when the hub is unreachable. The mechanism is the outbound queue + spill file system:

### Queue-based buffering (non-blocking, under 1ms)

- **`_outbound: queue.Queue[tuple]`** - `maxsize=1000`. All public methods (`heartbeat`, `checkpoint`, `kg_add`, `kg_supersede`, `kg_invalidate`, `drawer`, `ack_event`) call `_enqueue()`, which does `self._outbound.put_nowait(item)`. This is non-blocking and completes in well under 1ms.
- **Spill to durable JSONL on queue.Full** - When the in-memory queue is full (`queue.Full`), the writer thread moves the entire queue contents into `bridge_outbound_spill.jsonl` (appending in order), then appends the new item. The writer drains the spill file first on every loop iteration, preserving strict global order. This means writes survive hub unreachability via the spill file.
- **No drop without loss** - Only heartbeat telemetry may be dropped (per design comment: "Heartbeats are the only lossy telemetry and may still be dropped when the spill write itself fails"). All other event types (KG facts, artifacts, acks) are preserved via the spill mechanism.

### Circuit breaker for library calls

- **`_breaker_open_until` / `_breaker_failures`** - After `BREAKER_MAX_FAILURES` (5) consecutive delivery failures, the circuit breaker opens for `BREAKER_COOLDOWN_SECONDS` (30s). During this window, `_deliver()` raises `RuntimeError("circuit breaker open")`, which causes the writer to log and count the failure but **not** block the queue - the next item is already queued and will be retried after the cooldown.
- On success, `_breaker_success()` resets failures and closes the breaker.

### What "ticks the box" (evidence of offline capability)

The following mechanisms confirm the bridge writes offline/when hub unreachable:

1. **`bridge_outbound_spill.jsonl`** - If created, proves items spilled to disk when the in-memory queue exceeded 1000 items. Located at `PALACE_DIR/bridge_outbound_spill.jsonl`.

2. **Circuit breaker state** - After 5 consecutive delivery failures, the breaker opens for 30s. Recovery is automatic via the half-open probe (`now < self._breaker_open_until` check). The `breaker_opens` metric increments on each open.

3. **`_enqueue` spill path** - The code at `_enqueue` -> `except queue.Full` -> open `_spill_path` in append mode -> write all waited items + new item -> `os.fsync`. This is the definitive "tick": a spill file appearing means the bridge successfully queued offline.

4. **No-blocking public API** - Every public method's docstring claims "Non-blocking" and the implementation verifies `put_nowait` completes in under 1ms. The writer thread then drains the queue (and spill) asynchronously.

### Summary

| Question | Answer |
|---|---|
| Does the bridge write offline? | **Yes** - via `_outbound` queue + `bridge_outbound_spill.jsonl` spill file |
| What ticks the box? | Appearance of `bridge_outbound_spill.jsonl` OR 5 consecutive failures opening the circuit breaker for 30s |
| Is data preserved? | **Yes** for all non-heartbeat types (KG, artifacts, acks). Heartbeats may be dropped only if spill write fails. |
| Circuit breaker behavior | Opens after 5 failures, stays closed 30s, then half-opens for one retry attempt |

**Record:** This finding is filed as a MemPalace artifact alongside the bridge code review. No code changes required - the offline-write behavior is by design.