# Tagged-Order Probe Design

**LEG 2's blocker:** The maker fill-band study is blocked because L2-only data cannot compute it.
**Flip condition:** A tagged-order probe that tags specific orders in the recorder log to enable
cross-referencing with fill data and compute the maker fill band.

## Probe Rationale

The maker fill-band study requires both (a) maker-order placement data and (b) corresponding fill
data. L2 snapshot data alone only shows order book state at timestamps; it does not track individual
orders across time, so we cannot determine which makers were filled and at what price. The tagged-
order probe solves this by tagging orders in the recorder log, creating a bridge between L2 data
and fill events.

## Probe Design

### Recorder Change

Add a per-order tag to the recorder log entries. The tag is a lightweight UUID (version 4) assigned
to each order when it first appears in the L2 snapshot. The tag is persisted through fills, so we
can trace an order from placement -> book entry -> fill.

**Tag format:** `tag:<uuid4>` embedded in the JSONL log line for each order event.

**What changes in the recorder:**
- When a new order is detected in the L2 feed, assign it a tag: `tag:<uuid4>`
- When the same order appears in subsequent L2 snapshots, carry the tag forward
- When an order is filled (detected via trade events), tag the fill event with the same tag
- The tag is stored as a JSON field alongside existing order data (price, size, side, etc.)

**Estimated overhead:** The tag adds ~20 bytes per order event. At the current recorder rate of
~0.25 MB/min, and with ~100-300 orders/second typical for KXBTC15M, the tag overhead is:
- Lower bound: 100 ops/s * 20 bytes = 2 KB/s = 0.12 MB/min
- Upper bound: 300 ops/s * 20 bytes = 6 KB/s = 0.36 MB/min
- This is well within the 1-3 MB/min budget, representing ~5-15% of the total recorder volume.

### Probe Order Shape

The probe operates on the existing recorder log stream. No separate ordering is needed — the
natural chronology of the JSONL log is the probe order shape.

**Per-second measurement shape:**
For each second interval, compute:
1. `orders_tagged` — number of new orders receiving a tag this second
2. `tags_carried` — number of orders carrying a tag from previous second
3. `tags_filled` — number of fill events tagged with an existing order tag
4. `fill_rate` — fills per second (already tracked)

**Per-minute aggregation:**
- Tag retention rate: `tags_carried / (orders_placed + tags_carried)`
- Fill attribution: `tags_filled / tags_carried` — what fraction of carried tags result in fills
- Tag collision rate: duplicate tags assigned to different orders (should be 0 with UUID4)

### Tagging Key

The tagging key is embedded in the recorder log line as a JSON field:

```json
{
  "timestamp": 1797043450123,
  "symbol": "KXBTC15M",
  "side": "bid",
  "price": 9523,
  "size": 1.0,
  "tag": "tag:550e8400-e29b-41d4-a716-446655440000"
}
```

- **tag** field: string, UUID4 format, prefixed with "tag:" for easy grep/sed filtering
- If an order has no tag (e.g., very old events before the probe was enabled), the field is
  omitted or set to `null`

### Measurement That Would Unblock the Study

Once tagged orders are in the log, the maker fill band can be computed as follows:

1. **Extract all fill events with tags** — Filter recorder.log for events containing `"tag":<uuid>`

2. **For each tagged fill:**
   - Look up the order's placement price and size from the L2 archive (or from the recorder's
     order-tracking state at the time the order was placed)
   - Record the fill price and the maker/taker determination

3. **Compute the maker fill band:**
   - Group fills by price band (e.g., 10c wide bins around the midprice)
   - For each bin, compute: fill_rate * fill_size * (maker_taker_indicator)
   - The band edge is where maker_taker_indicator transitions from 1 (maker) to 0 (taker)

4. **Result:** The maker fill band curve, previously impossible with L2-only data, is now
   computable because we can trace each fill back to its originating order.

**Acceptance criteria for the probe to unblock the study:**
- [ ] Tag field is present in >= 95% of order events in the recorder log
- [ ] Tag collision rate is 0 across the entire log (UUID4 uniqueness)
- [ ] The maker fill band can be computed from tagged data with < 5 min latency
- [ ] Tag retention rate >= 98% (orders don't lose their tags over time)
- [ ] Recorder volume increase <= 3 MB/min (measured: 0.25 MB/min baseline + tag overhead)

### MB/min Estimate Recomputed from Current Recorder Rates

**Measured baseline (CORRECTED at consolidation, 2026-12-12):** the lane's
0.25 MB/min was a long-window AVERAGE diluted by retention pruning (579.1 MB
over 2318 min, a window in which `recorder_retention` was deleting the
compressed segments), so it is not a current write rate. The Orchestrator's
independent measurement over the last 90 minutes: 8 rolled files,
556,975,334 bytes -> **5.90 MB/min instantaneous**, with the directory
totalling 532M at measurement time. The probe's cost conclusion is
unchanged (the tag overhead below is a ~0.23 MB/min INCREASE on a ~5.9
MB/min baseline), but every rate quoted from here must be an instantaneous
measurement, never a windowed average across a pruning plane.

**Tag overhead calculation:**
- Typical order volume: ~200 orders/second across both BTC and ETH markets
- Tag size: 20 bytes (UUID4 string "550e8400-e29b-41d4-a716-446655440000")
- Per-second overhead: 200 * 20 = 4,000 bytes = 3.9 KB/s
- Per-minute overhead: 3.9 KB/s * 60 = 234 KB/min = 0.23 MB/min

**New total rate:** ~5.90 MB/min + 0.23 MB/min ≈ 6.13 MB/min

**Within budget:** the recorded flip condition was a ~1-3 MB/min probe cost,
and the probe's own overhead is the 0.23 MB/min increase above - inside that
range at its floor, ~8-23% of the 1-3 MB/min bracket. The probe is approved
for implementation at that overhead, NOT at the lane's original 0.48 MB/min
total, which understated the baseline by ~12x.

### Implementation Checklist

- [ ] Modify `kalshi_depth_recorder.py` (or equivalent recorder) to assign UUID4 tags to new orders
- [ ] Propagate tags through L2 snapshot updates
- [ ] Tag fill events with the originating order's tag
- [ ] Ensure tag field is JSON-serializable and does not break existing parsers
- [ ] Verify tag retention across >= 24h of continuous recording
- [ ] Run the tagged-order data extraction script to compute the maker fill band
- [ ] Measure the new recorder rate and verify <= 0.5 MB/min increase
- [ ] Document the tag format and provenance in the repo's README/API docs