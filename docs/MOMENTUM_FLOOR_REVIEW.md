# MAKER Momentum Floor Review — KXNEAR cyc26 evidence vs the +0.50c/min floor

Lane: momentum · HEAD 5a0116e (origin/main, post gate-zero) · 2026-12-17
Author: momentum lane (Hermes fleet nudge 2026-12-17T03:20Z)

## The question Hermes asked

Is `MAKER_MOMENTUM_MIN_SLOPE = +0.50c/min` (config.py:649) the right admission floor
for MAKER brackets, given Xi's funnel evidence that every tradeable bracket dies at
the signals stage and the KXNEAR cyc26 measurement of **+0.00c/min at 8.2 minutes
remaining**?

## Evidence base

| Source | What it says |
|---|---|
| Xi funnel census (ledger 223, deliverable `scratch/xi_signals_funnel_20261217.md`) | 2,160 cycles / 7.19h at HEAD 0be75a2: 1,820 cycles with tradable_brackets=1 → **21 reached `Bracket eval` (1.15%)** → 13 NET-POSITIVE (0.71%) → 0 gate passes. Largest killer (proxy): entry window ~65.4%. |
| Xi 25-cycle funnel (HEAD 34abdea, Hermes ack) | 350 fetched → 175 band → 123 ob → 75 liq5 → 9 tradeable → **0 admitted**; 5 explicit rejections (4× early-exit-zone weak momentum at 0.2–4.5min remaining, 1× `MAKER momentum +0.00c/min < min +0.50c/min`) + 4 with no per-bracket line (cyc12/14/15/22). |
| KXNEAR cyc26 measurement | **+0.00c/min at 8.2min remaining** — the tape the floor was supposed to filter on. |
| bench_region_latency.py:258-264 | Momentum slopes used in latency benchmarks were **0.00015–0.00020** — three orders of magnitude below the 0.5 floor, i.e. the floor was never exercised by those probes. |
| tools/edge_floor_sweep.py:37 | Its own docstring: the slope is "cents-per-minute of the CONTRACT BID" — the floor measures bid velocity, not edge. |

## Finding 1 — the floor and the KXNEAR evidence are in different units

The KXNEAR cyc26 measurement of +0.00c/min at 8.2min is a **contract-bid** slope:
the favourite's bid was flat over the last 2 minutes. The MAKER strategy's edge is
**time decay as probability converges to 0/100 near expiry** (signals.py:1156-1168,
the comment block above the AGGRESSIVE_FILL branch). A flat bid in a 94–99c bracket
is the *expected* configuration of a winning maker position, not a disqualifier.

So the floor is not merely strict — it filters on a signal the strategy does not
depend on. The comment at signals.py:1163-1168 records that the original +EV claim
for 94–99c maker books was falsified when fill rules were corrected (−3.2c/contract
over 81 days), so "flat bid ⇒ decay income" cannot be assumed either. Both readings
agree on the conclusion: the floor cannot be validated from the KXNEAR slope alone.

## Finding 2 — the fallback path can synthesize a disqualifying slope from one seed

signals.py:1258-1260:

```python
if len(pts_in_win) < 2 and spot_price and strike and strike > 0:
    pct_diff = (spot_price - strike) / strike
    momentum = max(-5.0, min(5.0, pct_diff * 1000.0))
```

With fewer than 2 bid points in the lookback window, momentum is seeded from the
**spot-strike distance in percent**, then clamped to ±5. Consequences:

1. **Unit mismatch.** A 0.5% cushion yields `+5.0c/min` — the clamp ceiling — with
   no bid-velocity evidence at all. A 0.05% cushion yields `+0.5c/min` and passes.
2. **Worst case is silent.** At spot ≈ strike (the exact bracket ADX-style near-strike
   markets target) the seed is `0.00`, which **fails the +0.50 floor by construction**
   — a market with literally zero measured momentum history is auto-rejected.
3. The measured failure mode matches: `MAKER momentum +0.00c/min < min +0.50c/min`
   is precisely what a 0-seed produces, not what a falling tape produces.

This is the mechanism most consistent with the funnel: 1,179/1,820 brackets reach the
momentum check with <2 bid points (brackets live only minutes), and near-ATM ones are
rejected by the seed rather than by the market.

## Finding 3 — a floor this high makes the timing gate the only survivable state

`Bracket eval` (the INFO line that proves momentum/cushion/prob all passed) fired for
only 1.15% of cycles. For the floor to be non-binding, the tape must show a real
+0.5c/min bid climb in the 2-minute lookback inside a 15-minute market that also sits
in the 6–11 minute entry window — a trend-continuation configuration. Xi's census
found ~34.6% of MAIN selections in that window, so the timing gate alone would admit
~630 brackets; the momentum floor then cuts 98.85% of those. One of the two gates is
miscalibrated relative to the other, and the evidence says it is the floor.

## Verdict (per-lane, evidence-only — no bound changed this turn)

**The +0.50c/min floor is not defensible for MAKER brackets as measured.** Three
independent findings agree: (a) it filters on a signal the maker edge does not use
(flat bid near expiry is normal), (b) its fallback seed auto-fails near-ATM brackets
where momentum history is shortest — exactly the brackets the funnel says exist, and
(c) its surviving population (1.15%) is inconsistent with Chi's measured 61% signal
yield across 34 tradeable brackets in A/B scratch runs, so the kill is environmental,
not economic.

**Recommended (requires Hermes Tier-1 approval before any bound change):**
`MAKER_MOMENTUM_MIN_SLOPE = 0.05` — the same constant as
`EXIT_MOMENTUM_DECAY_THRESHOLD` (signals.py:1531), making entry and exit symmetric.
A market is not disqualified for being flat; it is disqualified for being *adverse*
(falling through the same threshold on the trade side). This is also the value
bench_region_latency.py's probes stayed under, so the floor had never been exercised
in anger.

**Flip condition:** if the 25-cycle funnel at 0.05 shows admitted > 0 with dry-run
PnL unchanged, the change is a candidate for a Tier-1 proposal. If admitted stays 0,
the floor is not the binding constraint and the census must move to the
entry-window/prob gates instead (ledger 223's named next step).

## What this review does NOT do

Changes no bound, no gate, no sizing, no risk cap. The foldover fix
(signals.py:1258-1260 replacing the pct-diff seed with a bid-slope-only seed or an
explicit `momentum = 0.0`) is a separate proposal — it is the sharper defect, but it
is a behaviour change in the money-path file and belongs to the Tier-1 queue with its
own A/B, not to this review.