# Go / No-Go Report Template (mandatory six-line minimum)

Verbatim minimum from arXiv 2611.18934 ("Short Windows, Unmodelled Costs,
Unknown Cutoffs: A Pre-Registered Evidence Audit of 91 LLM Trading Papers",
Henry Zhang, Nov 2026; PDF read 2026-12-03). That audit's ten-field rubric
found: of 75 papers with a trading test, 51% deduct no trading costs, only 9%
model costs from data, only 9% report a multiplicity-adjusted result, and
just five papers combine deducted costs, a leakage control and a reported
trial count. The paper's own words: "Six lines would let a reader judge any
LLM trading result in a minute:"

1. **the test window, dated, and the number of assets;**
2. **the main model and its training cutoff, and whether the test lies after it;**
3. **the cost model, with the breakeven cost at which the result vanishes;**
4. **the number of strategies, prompts or configurations searched before the reported one;**
5. **a multiplicity-aware statistic (deflated Sharpe or a reality check) at that count;**
6. **a benchmark-relative or composition-matched null.**

The paper closes: "A research loop can produce these lines by construction
rather than by discipline." HydrogenBot is that loop, so every field is
answered from pipeline evidence, never from prose:

| # | Paper's line | HydrogenBot evidence by construction |
|---|---|---|
| 1 | dated test window + asset count | Parquet partition manifest: dates, venue/timeframe buckets, distinct windows per bucket, BTC/ETH/SOL/XRP counts |
| 2 | construction cutoff vs test | strategy constants' git history (band/pivot commit dates) strictly earlier than the OOS window dates; the recorded-data sweep's split recorded per run |
| 3 | cost model + breakeven | fees.py/expiry_core schedule hash (Kalshi quadratic maker 0 on BTC/ETH 15m, Poly US maker 0; unknown series fail closed), PLUS the breakeven entry band computed from measured win|fill vs entry price |
| 4 | trials searched | the walk-forward grid size (486 default), sub-band sweep count, and every prior rejected candidate on the same data - seeds never count as trials |
| 5 | multiplicity-aware statistic | Benjamini-Hochberg adjusted verdicts over the sub-band sweep (BH validated against R p.adjust), reported beside the raw |
| 6 | benchmark-relative null | the taker-at-ask measured baseline (-1.388c/contract on 15,102 real windows) as the composition-matched null; every maker claim must beat it under identical gates |

**Verdict block** (after the six lines): GO / NO-GO with the binding reason;
the 95% LCB of net EV per contract from the 10k-iteration stationary block
bootstrap; +30s and expiry markouts; max drawdown against the tiered shield
(-3%/-6%/-10%). If NO-GO, state the exact breakeven entry band or the
toxicity filter that would restore positive EV - a rejection with the
condition for reversal is a result; a bare rejection is not.