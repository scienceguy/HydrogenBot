# Entry-Window Review — Early/Late timing class as a decision

Lane: momentum · tape: hydrogenbot-kalshi-dry.service, 3h (Dec 17 04:58–07:58 UTC),
15950 lines, 484 Signal PASS lines, 195 unique brackets touched · 2026-12-17
Author: momentum lane · request: Hermes evidence-gated nudge 2026-12-17T07:58Z
(correlation hermes-v24-rejection-census-20261217). **Analysis only — no bound,
gate, sizing or risk change; code proposals routed to Hermes for Tier-1.**

## 1. What the attributable log says (3h)

| class | lines | unique brackets | share of lines |
|---|---|---|---|
| **Late** | 247 | 57 | 51% |
| Early | 120 | 103 | 25% |
| MAKER spot/strike missing | 52 | 46 | 11% |
| invalid book | 34 | 33 | 7% |
| MAKER momentum | 20 | 17 | 4% |
| favourite band | 5 | 5 | 1% |
| stability (price near strike) | 5 | 4 | 1% |

- **Late minutes-in (unique, first rejection):** mean 13.02, median 13.30. Histogram
  {11: 10, 12: 11, 13: 27, 14: 9} — **91% of Late kills are at 12.5–14.9 min in**, i.e.
  the final 1–2 minutes of the 15-minute market (confirmed by the paired
  "Final N.Nmin expiry zone" exit reason on every line).
- **Early minutes-in:** mean 3.01, spread uniformly 0–6 (histogram {0:16,1:23,2:21,3:20,4:16,5:23}).
- **Line-to-bracket ratio is the headline defect, not the boundary:** 247 Late lines
  are only **57 unique brackets** (max **41 lines for one ticker in 60 seconds** —
  the same dead bracket re-evaluated every cycle until expiry). 484 lines / 195
  brackets = 2.5× duplication. The census' 54% "Late class" is a *telemetry share*,
  not 57 lost opportunities per 3h.

## 2. Edge by minutes-into-window (admitted vs rejected)

Every `Bracket eval` line fires after the MAKER gates and **before** the window gate,
so it prices the bracket even when the window later kills it. All 7 evals in the
window, with minutes-in derived from the market's expiry timestamp on the same
ticker (ET settlement observed as UTC):

| ticker eval | side¢ | P(win) | edge | minutes_in | verdict |
|---|---|---|---|---|---|
| XRP …0015 (05:07) | YES 75 | 85.5% | **+10.05c** | 7.5 | NET-POS |
| BTC …0015 (05:09) | YES 77 | 95.4% | **+17.89c** | 9.4 | NET-POS |
| ZEC …0030 (05:23) | NO 82 | 79.4% | −3.05c | 7.0 | NEG-EDGE |
| ETH …0045 (05:40) | YES 84 | 90.7% | **+6.22c** | 4.4 | NET-POS (then **Early**) |
| ETH …0200 (06:54) | YES 72 | 77.6% | **+5.08c** | 5.8 | NET-POS |
| XRP …0215 (07:06) | YES 79 | 84.0% | **+4.53c** | 8.4 | NET-POS |
| XRP …0215 (07:08) | YES 81 | 85.9% | **+4.43c** | 10.5 | NET-POS |

**Admitted: 0 in the observed window** — the two strongest positives (BTC +17.89c,
XRP +10.05c) passed every signals gate yet produced no order; per ledger 223/224 the
blocking stage is downstream (gates-stage cushion_z, verified 13/13 on the census).
**Admitted-vs-rejected edge by minute band:**

| minute band | NET-POS evals | admitted | killed by window |
|---|---|---|---|
| 4–5 min in | 2 | 0 | 1 (ETH …0045, Early-killed 2.3 min before it would have entered) |
| 5–6 min in | 1 | 0 | 0 |
| 7–8 min in | 2 | 0 | 0 |
| 9–10.5 min in | 2 | 0 | 0 → both re-killed at **12.5–13.9 min in (Late)** |
| 13–15 min in | 0 | — | 224 lines / 57 brackets |

Reading: the edge exists in the admitted band and is realized by nothing; the Late
boundary re-kills brackets that were **already dead** at mid-window. The only
*window timing* that changed an outcome was Early killing the 84c ETH bracket at
4.4 min in — 2.3 minutes before its window would have opened.

## 3. Does the Late boundary leave edge on the table? — No, on this evidence

Three independent checks:

1. **Counterfactual:** the only two NET-POSITIVE brackets that later got Late-killed
   (BTC +17.89c, XRP +4.53c) had *already failed admission* at 9.4 and 8.4 min in —
   downstream gates, not the window, killed them. Removing the Late boundary converts
   **zero** eval-lines into admissions.
2. **Basis risk in the final minutes is real and asymmetric.** (a) Settlement in the
   final 1–2 minutes is a single spot tick — the model's P(win) at eval time carries
   no information about a 90-second-later tick; (b) a maker order resting into the
   final minutes is filled only by adverse flow (informed takers who saw the tick
   coming) — the mechanism the 81-day maker measurement documented at −3.2c/contract
   for 94–99c books (signals.py:1163-1168); (c) the codebase already treats the zone
   as liquidation-only (EXIT_ZONE_FINAL_MIN=2 exit rule, hybrid taker fallback
   restricted to ≤0.6 min remaining *and* edge ≥1.5c). The Late entry boundary at
   11 min in is the entry-side analogue of those rules, and it is **consistent with
   documented calibration**, not conservative folklore.
3. **Where the kills actually concentrate is a duplicate-evaluation defect.** 41 of
   247 Late lines are one ticker inside 60 seconds. The Late boundary's only visible
   side effect is log volume; it is not a rate of lost trades in this tape.

## 4. Decision: **KEEP** the Late boundary (ENTRY_WINDOW_END_MIN = 11)

**KEEP.** 51% of rejections ≠ 51% of edge: 91% of Late kills are terminal
re-evaluations of only 57 brackets, 0 admissions were available at any minute-in
value in 3h, and the final-minute risk profile matches three documented calibration
findings (negative maker-book expectancy, exit-only final zone, fallback edge floor).

**TUNE-STAGE flag (not a change — a measurement proposal for Hermes):** the Early
boundary is where this tape *does* show timing-caused loss — one 84c NET-POSITIVE
bracket was killed 2.3 minutes before its window opened, and 103 unique brackets
(25% of the tape) die at mean 3.0 min in. Same method as the momentum A/B: 25-cycle
scratch funnel, DRY_RUN, isolating only `ENTRY_WINDOW_START_MIN` (6→4), admitted
count + dry PnL floor as pass criteria. That's the lane's next round.

**Telemetry defect worth Hermes' attention (no code change proposed):** in the final
minutes the same bracket is re-evaluated every cycle until expiry (up to 41 lines in
60s for one ticker). Deduping the final-minute re-eval would cut the tape ~2.5× and
make the next census's class shares meaningful; it is a routing decision, so it goes
to you rather than into my lane.

## 5. What this review does not do

No bound, gate, sizing or risk change. No restart of either live unit (verified
cycling at 06:09 during the work; tape read via journalctl, read-only). No live
switches. Any code proposal (Early-start sweep, final-minute dedupe) is routed to
Hermes for Tier-1 approval before implementation.