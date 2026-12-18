# v11 maker-fill markout measurement (1s / 3s / 10s)

Executed UTC: 2026-12-18T09:36:54Z. Published HEAD at measurement: 6fdf07b.

## What was measured

The v11 objective's named 1s/3s/10s post-fill markouts, computed from the
kalshi-depth recorder's own output with `tools/v11_markouts.py`:

    .venv/bin/python -m tools.v11_markouts <dir> --out <md> --json-out <json>

Signed adverse move per trade = sign(taker_side) * (mid_{t+h} - mid_fill),
in cents; a POSITIVE value means the mid moved WITH the taker after the
fill, which is adverse for the liquidity that was resting at that price.
Horizon target = orderbook_ts + h; the book record is the nearest one at
or after the target within BOOK_TOLERANCE_MS (+/- 2s, ties at-or-after).

## Sample and filter (stated, not implied)

- Window: trades with recv_ts >= 2026-12-18T09:30:00Z, i.e. ONLY rows
  written after the recorder restart that activated the probability-unit
  convention. Rows from the earlier cents era are excluded by construction;
  mixing the two would be a units error, and an earlier attempt measured
  exactly that error (a 2834-cent mean adverse move that was the unit
  mismatch itself, recorded in ledger entry 265 and removed before
  publication).
- Series: KXBTC15M only. 7,417 trades; 143,709 book records in window.
- mid_fill is a PROBABILITY: (yes_bid + yes_ask) / 200.0 of the last
  logged book row at or before the fill, within MARKOUT_BOOK_MAX_AGE_MS
  (10s). orderbook_ts is that row's ts.

## Result (first honest measurement)

| Horizon | Computable | Total | Mean adverse (cents) | Median (cents) |
|---|---|---|---|---|
| +1s | 7,414 | 7,417 | +0.17 | 0.00 |
| +3s | 7,414 | 7,417 | +0.17 | 0.00 |
| +10s | 7,414 | 7,417 | +0.26 | -0.00 |

Unmeasurable: 9 trades per horizon, all "mid_fill absent" (no book row
within the age bound); they are counted, never zero-filled.

Evidence files (sha256):
- /tmp/opencode/v11_markouts_prob_era.json 4342545c1bda9d7801bf1d40ad2e665ef53201025a7d12907c7db8bc5e74d5d1
- /tmp/opencode/v11_markouts_prob_era.md 030fa1eb482a07e02fa83242d99c8ccc215069c6a46952d3baee2dd27cab0e33

## What it says

- Maker fills pay a small, horizon-growing adverse markout: +0.17c at 1s
  rising to +0.26c at 10s, against a ZERO maker fee on KXBTC15M. The
  measured taker-at-ask drag on this venue family is 2.024c/contract, so
  the maker's execution cost is roughly 8-13% of the taker's fee drag.
- The median is 0.00c: the distribution is centered at no move with an
  adverse tail, consistent with selective (toxic) flow rather than a
  uniform drift.
- Corroborating bucket analysis (lane alpha, archived): the yes/no
  asymmetry grows with horizon (+0.24c at +1s to +1.58c at +10s
  dollar-weighted), concentrated below 60c; the dominant 90-100c bucket
  shows near-zero asymmetry. Sample caveats: one series, one hour,
  small n per low-price bucket.

## What it does not yet say (UNMEASURED)

- Loser/winner fill asymmetry: the recorder does not capture queue
  position at fill, so "was this fill toxic" cannot be separated from
  "was this fill simply in the direction of the market".
- ETH15M and Polymarket US equivalents are not in this sample.
- The sample is one hour of one series; per-bucket claims carry their n.

## Next measurement

Queue position at fill (the recorder must record it before this becomes
computable) to distinguish avoidable adverse selection from structural
edge erosion. Until then no v11 sizing or band decision is justified by
this number; it is a measurement, not a verdict.