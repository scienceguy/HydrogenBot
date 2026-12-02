# Strategy evidence review — 2026-12-01

Purpose: record what was actually measured, so no one re-runs these candidates
expecting a different result. Every number below comes from real recorded data
or from a named third party's published measurement, not from a fitted backtest.

## Verdict

No candidate currently has demonstrated positive net-of-fee expected value.
The $3.25M dry-run target is therefore not being approached. Engineering
correctness (green suite, parity, audit closure) does not change that.

## Candidate measurements

### 1. Taker at the ask (Kalshi 15-minute)
- 15,102 real KXBTC15M windows with a usable ask about 3 minutes before close
  (DegenHedge windows.parquet, sha256 verified against published CHECKSUMS).
- Buying at ask with the real 0.07 quadratic taker fee: **-1.388c per contract**
  overall, and negative in every 10c bucket including underdogs.
- Closest bucket: 90-99c at -0.449c, of which about 0.269c is the taker fee.
- Independent corroboration: DegenHedge's own published feed finished 0.55
  points below breakeven before fees, and 95-99c late entries won 96.75% at an
  average 96.74c price, i.e. no edge before fees.

### 2. Naive maker at the bid on the favorite
- botforkalshi ran this live and on paper (Jul 19 - Aug 3 2026, nine 15-minute
  crypto series): 815 contracts, average fill 49.5c, won 45.3% against the
  49.5% the prices implied. Paper lost about 5.87c per contract; 207 live
  contracts lost about 5.79c.
- Cause: a resting order on the favorite fills when someone sells down to it,
  which is when that side stops being the favorite (adverse selection).
- Our own maker-at-bid upper bounds (+2.367c YES 10-20c, +2.676c NO 20-30c)
  assume every quote fills and are therefore ceilings, not edges.

### 3. Final-minute GBM pricer on the partly observed settlement average
- 229 recorded final-minute seconds across four windows with official strikes
  and results from Kalshi's public API.
- The book mid beats the pricer: Brier .03415 (book) vs .03750 (pricer), log
  loss .11377 vs .11802. A model that is less accurate than the price it would
  trade against has no capturable edge.

### 4. Polymarket US lead-lag versus Kalshi
- 1,346 Poly rows and 10,008 Kalshi rows over 2h23m on 2026-12-01.
- Best positive-lag correlations are only 0.019-0.158, and Poly's response after
  larger-than-spread Kalshi moves is smaller than the Poly spread.
- Structural note: Kalshi's hourly KXBTCD is a ladder of absolute strikes, not
  direction-vs-open, so there is no like-for-like hourly comparison. Cross-venue
  differences here are basis deviation, not arbitrage (rule 10).
- Poly spreads: BTC 1.61c mean, ETH 5.20c, SOL 5.48c, XRP 6.95c, so most
  apparent discrepancies are untradable anyway.

### 5. Locked-settlement maker
- Strict mathematical locks occur in **0 of 21 recorded windows**. With 60
  prints, one remaining print at 0 or 2x current moves the average by about
  $1,000 at BTC $61k, while strikes sit within a few dollars of the running
  average. A strict lock cannot occur before the final print.
- In the last 15 seconds, only 10 of 293 quotes (3.41%) were below 99c, all in
  one window. Ex-post net was +8.14c in that subset but -0.0072c excluding it.

### 6. Options-implied fair value for the hourly ladder
- Deribit does provide free timestamped chains bracketing Kalshi's strikes.
- Sampled model probability 42.83c against a 40c YES ask: a 2.83c gap, only
  0.15c above spread plus raw taker fee, and inside the hurdle after
  one-contract rounding.
- Nearest options expired 12.6 hours after Kalshi, so there is no genuine
  expiry alignment. Stopped without infrastructure.

## What this means

1. The Kalshi 15-minute book is well priced. Buying at ask loses money in every
   bucket, and selling into a resting bid gets you filled at the wrong time.
2. A final-minute edge cannot come from a strict settlement lock, because the
   arithmetic never produces one until the final print.
3. Any remaining edge has to be an information advantage measured against the
   book, not a re-parameterized GBM. The candidates not yet exhausted are:
   - **Latency**: sub-second spot/index updates versus Kalshi's own book, which
     needs per-millisecond recording we do not currently have.
   - **Queue position**: being early in the resting queue on the winning side,
     which requires real order-level fill evidence rather than BBO snapshots.
   - **Other series**: hourly/daily ladders where an independent fair value
     (options-implied) can be aligned on expiry, unlike the failed 12.6h
     mismatch above.
4. The 24-hour recording currently running is the minimum viable evidence for
   any of these. A 24-hour statistical screen still needs about 21h36m more
   data at the time of the last measurement.

## Evidence artifacts

- `taker-ev-external-2026-12-01.md` (15,102-window taker EV table)
- `alpha-pricer-validation.md` (pricer vs book Brier/log loss)
- `alpha-polyus-efficiency.md` (lead-lag cross-correlations)
- `alpha-locked-settlement-maker.md` (strict locks and last-15s quotes)
- `alpha-options-implied-feasibility.md` (options-implied gap)
- MemPalace: art_20261201T053225_29c7cb5d9421, art_20261201T062134_ab1b5e7443e3,
  art_20261201T160213_022118364b63, art_20261201T230240_a56d39956ba1

## Addendum: maker-path OOS validation and audit closure

- Walk-forward OOS validation of the maker path (21 NO trades) is **not
  validated**: the Wilson-95% EV lower bound is -19.7119c, the last-two-day
  split is -$0.0800/trade, and the NO 80-89c subgroup that drove the gains has
  a -11.1472c lower bound. No subgroup has 100+ trades with a positive lower
  bound. The harness showed no look-ahead (0/21 same-print fills).
- Beta's entry-frequency replay of the production config produced 84 signals,
  27 risk-approved orders and 21 fills over five days (4-5 orders/day), so the
  isolated soak's zero orders after 7+ hours is a runtime mismatch, not normal
  selectivity. Root cause is being investigated; the soak runs fe12df1, which
  predates the 1s spot rule.
- ponytail-audit: all 13 findings resolved. Alpha's final money-path review
  found 1 must-fix (non-object JSON root), already fixed in 7d6e74f with a
  regression test. Gamma's final review added 2 more (expired ladders,
  fill-model epoch isolation), both fixed in e5e596c. Suite 2148 passed,
  0 failed, 10 skipped.
- Next evidence: real trade prints and queue position, since BBO snapshots
  cannot resolve maker fill feasibility. The settlement recorder is being
  extended to capture the Kalshi trade channel.

## Addendum 2: real trade prints and what they actually show

With real Kalshi trade prints (137k unique ids over 2026-12-02) I measured
resting-bid fill feasibility instead of assuming it:
- Resting NO bids at the mirror of the YES ask filled 45-80% of the time within
  30 seconds, depending on bucket.
- The captured spread is almost exactly 1c per contract (the bid-ask spread),
  so maker PnL equals taker PnL plus that spread.
- This sample's positive PnL is DIRECTIONAL, not a maker edge: BTC fell during
  the window and buying NO at the ask was also profitable in several buckets
  (NO 60-69c: taker +13.363c, maker +14.365c). Maker-minus-taker is just the 1c
  spread, not a new return source.
- Since taker-at-ask measures -1.388c on 15,102 windows, capturing 1c of spread
  does not make that strategy positive either. No new edge has been
  demonstrated by having real prints; the data eliminated a hopeful story.

## Addendum 3: near-flat check

The only reason spread capture could carry a strategy is flat conditions. In
the one near-flat window in the print sample (<0.05% spot move), resting NO
bids lost -41.539c per contract and taker lost -42.539c: the 1c spread is real
but irrelevant when there is no directional return to add it to. Every win in
the earlier, larger sample came from trend, not from making.

## Addendum 4: order flow

The last untried information source was the trade stream itself. Across 350
flow buckets with forward mid data, the correlation between signed order-flow
imbalance and the next 15 seconds of mid-price movement is **+0.0350** — no
usable relationship. A large-|flow| threshold rule produced one test trade,
which is not a sample. Order flow does not predict the Kalshi 15-minute book
either.

## Final conclusion

Every candidate has been measured and rejected on real data: taker at ask,
naive maker at bid, the final-minute GBM pricer, Polymarket lead-lag, locked
settlement, options-implied fair value, maker fill feasibility, and order flow.
There is no demonstrated positive-EV strategy here, and $3.25M of dry-run P&L
is not a credible near-term outcome. Continued work should be limited to
evidence collection (the 24h soak and recorders) and to a genuinely new
information source if one becomes available, not to re-parameterizing these
rejected approaches.
