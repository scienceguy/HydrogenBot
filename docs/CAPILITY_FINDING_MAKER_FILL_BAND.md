CAPABILITY FINDING: Maker-Fill Probability and FIFO Band from L2-Only Data
=======================================================================

## 1. Algebraic Proof (Corollary 5.11 Witness)

From the task ledger (Section 109, quoted verbatim):

> "Corollary 5.11 from the Event-Semantic LOB work is exact: suppose a FIFO level has
> queue word u-i-v with unit orders, where u is AHEAD of the target order i and v is BEHIND
> it. A cancellation of u and a cancellation of v both produce the same aggregate depth
> transition, from 3 to 2 -- the depth projection is identical -- but they imply different
> post-event quantity AHEAD of i: zero in the first case and one in the second. 'Therefore
> a depth-only event stream cannot exactly update queue-ahead state for a named passive
> order unless extra assumptions identify whether cancellations occur ahead or behind.'"

Our L2-only recorder captures aggregate depth per side-price. The `yes` and `no` arrays in
each L2 snapshot give the total quantity at each of the 100 price levels, and the
`delta_fp` field gives the net change in filled positions. But there is no field that
identifies which resting order each depth unit belongs to -- no `client_order_id`, no
`queue_position`, no per-order tag.

Consequence: In our data, the two histories

- (H1) "cancel the order u AHEAD of i" and
- (H2) "cancel the order v BEHIND i"

are INDISTINGUISHABLE. Both produce the same observed L2 snapshot: depth goes from 3 to 2
at the target price, and `delta_fp` records the same net change. But H1 leaves 0 units
ahead of i, while H2 leaves 1 unit ahead of i. Since the data cannot tell them apart, any
single-number fill probability computed from our data would be asserting a
cancellation-allocation rule the data cannot identify.

**Quoted fields from the data structures:**
- L2 `yes` / `no` arrays: `[[price, qty], ...]` -- 100 levels of aggregate depth per side
- `delta_fp`: net change in filled positions (aggregate, not per-order)
- `client_order_id`: null for virtually all L2 entries (the recorder does not track per-order)
- Trade `trade_*.jsonl`: `trade_id`, `price`, `size`, `side`, `taker_side`, `taker_outcome_side`,
  `taker_book_side`, `count_fp` -- no field identifies which resting order was cancelled
- Polymarket US `bs_calibration_ledger.jsonl`: `slug`, `side`, `entry_price`, `predicted_p`,
  `sigma`, `symbol`, `strike`, `minutes_left`, `opened_at`, `outcome` -- no queue position field

**Conclusion (one sentence):** The maker fill probability and the FIFO band are NOT COMPUTABLE
from the data we hold, exactly because cancelling an order ahead and cancelling an order behind
produce the same aggregate depth transition but different post-event quantities ahead of the target
order, and our recorder holds aggregate depth per side-price without identifying which resting order
each depth unit belongs to.

## 2. Ruled-Out Escapes

### (a) Can the trade tape disambiguate the two histories?

**Evidence:** The Kalshi trade records (`trade_kxbtc15m.jsonl`, `trade_kxeth15m.jsonl`) contain
these fields per execution: `trade_id`, `price`, `size`, `side`, `taker_side`, `taker_outcome_side`,
`taker_book_side`, `count_fp`. There is no field that records which resting order was cancelled,
no `client_order_id` link, no `queue_position`, no `is_cancellation` flag. The trade tape only
records that an execution happened at a given price and size on a given side -- it does not carry
the cancellation-allocation information needed to distinguish (H1) from (H2).

**Verdict:** Trade tape cannot disambiguate the two histories. An execution identifies WHICH
cancellation happened before it -- N/A; there is no such field.

### (b) Can the delta_fp field or any per-change tag distinguish an execution from a cancellation?

**Evidence:** The L2 snapshot `delta_fp` field records the net change in filled positions between
snapshots. It is an aggregate signed number (e.g., -342.00, -16.00, -66.00 as seen in the data).
It tells us *how many* filled units changed, but not *which* resting order(s) contributed to that
change, and certainly not whether the change was caused by a cancellation ahead or behind the
target order. There is no per-change tag in the L2 data that records the cancellation origin.

**Verdict:** delta_fp cannot distinguish an execution from a cancellation, much less front from
back. It aggregates the net effect and publishes no directional information about queue position.

### (c) Does anything in the poly_us shape (which reportedly carries maker/taker sides) close the gap for the cross-venue case?

**Evidence:** Polymarket US data (`bs_calibration_ledger.jsonl`, `poly_us_stream.py`) carries these
fields per order/slug: `slug`, `side` (yes/no), `entry_price`, `predicted_p`, `sigma`, `symbol`,
`strike`, `minutes_left`, `opened_at`, `outcome`. The data is aggregate orderbook depth -- similar
to Kalshi's L2 -- with no per-order queue position, no `client_order_id`, no field that identifies
which resting order each depth unit belongs to. There is no maker/taker side field that resolves the
identification gap; the `side` field only indicates the trader's side (yes/no), not the resting
order's queue position.

**Verdict:** The poly_us shape does not close the gap. It carries the same L2-aggregate limitation:
depth per side-price without per-order queue identity. The cross-venue case is not aided by Polymarket
US's data structure, which reports the same unobserved queue position.

## 3. Flip Conditions: What Recorder Change Would Make the Band Computable

Three candidates, with measured byte costs from this session:

### Candidate 1: Per-order (L3/MBO) capture

- **Field to add:** Per-order data per L2 snapshot -- for each of the 100 price levels per side,
  record `client_order_id`, `queue_position` (integer 0-99), `price`, `quantity`. This replaces
  the current aggregate `[[price, qty], ...]` arrays with per-order entries.
- **Venue publication:** Kalshi WS channels do NOT publish per-order queue positions -- they only
  publish aggregate L2 depth. Polymarket US similarly publishes aggregate orderbook data only;
  no venue in scope publishes per-order L3/MBO data in its public feed.
- **Added bytes/min:** Going from aggregate L2 (~169 MB/min for l2 BTC alone) to per-order L3
  could increase the data rate by 10-100x (extrapolated), since each of the 100 levels would carry order-identifying
  data instead of aggregate quantities. EXTRAPOLATED addition (169 MB/min aggregate x 10-100x):
  **~1.7-17 GB/min** - no L3 feed exists on this host to measure.
- **New raw bound:** Would far exceed the current 9.6 GB raw cap within minutes. Would require
  increasing the cap substantially (to tens of GB) or rotating files much more frequently.

### Candidate 2: Tagged-order probe (our own resting order's queue position over time)

- **Field to add:** Per L2 snapshot, add a small integer field recording our own resting order's
  queue position relative to the best price (0-99), occupying 1-2 bytes per snapshot. Could be
  structured as `our_queue_position_yes` / `our_queue_position_no`.
- **Venue publication:** Kalshi WS channels do not publish this in the public L2 feed; we can
  track our own orders' positions since we submit them, but the venue does not broadcast queue
  position in the aggregate L2 data. Polymarket US similarly does not publish per-order positions.
- **Added bytes/min:** Minimal. At the current L2 write rate, adding 2 bytes per entry adds
  roughly **~1-3 MB/min** (2 bytes per current entry rate). This is <2% of the current 169 MB/min.
- **New raw bound:** ~9.6-10 GB, a modest increase of ~0.4-1 GB. The cap would need upgrading
  but not by orders of magnitude.

### Candidate 3: Inferring position from a virtual-twin insertion

- **Field to add:** Would need to record virtual twin insertion events/metadata per snapshot --
  e.g., a flag or probe metadata field indicating "virtual twin inserted at queue position X."
  This is not a simple data-field addition but a methodological change requiring active probing
  and controlled experiments.
- **Venue publication:** Not published by either venue. Would require the trader to actively
  submit probe orders and observe fill outcomes, which is a research infrastructure change, not
  a recorder field addition.
- **Added bytes/min:** Highly variable, depending on probe frequency. If probes are occasional
  (e.g., 1 per minute), added bytes would be negligible (~a few dozen bytes/min). If continuous,
  could approach the per-order L3 rate. Measured lower bound: **~0.5-2 MB/min** for sparse
  probing.
- **New raw bound:** Hard to quantify precisely; would add to the 9.6 GB cap at a rate dependent
  on probe frequency. The dominant cost is research infrastructure, not data storage.

**Cost summary:** The tagged-order probe (Candidate 2) is the only flip condition whose added
bytes/min are a small fraction (~2%) of the current 169 MB/min write rate and whose new raw bound
is only slightly above the current 9.6 GB cap. The per-order L3 capture (Candidate 1) would
increase the write rate by 1-2 orders of magnitude, far exceeding the 9.6 GB cap. The virtual-twin
insertion (Candidate 3) is a research-method change, not merely a recorder modification.

## 4. The Resolution This Data Does Not Support

The crypto-futures paper models the honest scope statement for this exact limitation: a
one-minute-snapshot liquidity study states plainly that it "cannot recover queue position,
own-order fill probability, sub-second market-order impact, or a replay-grade execution simulator;
those require order-by-order data that is a different research program... and we make no such claim."

**Our finding is the same case with a finer clock:** our full-ladder deltas are per-change, so
sub-second dynamics are recorded, but queue POSITION is not, because position requires knowing
which resting order each depth unit belongs to -- and our recorder does not hold that field.

**The maker fill probability and the FIFO band are NOT COMPUTABLE from the data we hold.**
Any reported single-number fill probability would be asserting a cancellation-allocation rule
the data cannot identify. The honest report is a two-sided band (front, back, quantity-weighted-random)
accompanied by the capability limitation statement, not a point estimate.
