# v11 sweep acceptance: measured result and why it is what it is

Executed UTC: 2026-12-18T15:1xZ. Published HEAD at writing: 3c1d5a5.

## What was measured

The directive's acceptance criteria, run over the recorded dry-run tape
through the named sweep surface:

    .venv/bin/python -m tools.sweep_harness --v11-tape --output <dir>

The surface delegates to tools.v11_sweep (one implementation - the
delegation is verified byte-identical to the direct driver). The tape is
the published baseline: 141 Kalshi rows (118 settled at +5.1772, 23 early
exits at -7.2200, total -2.0428) reconstructed by load_trades().

Reported at base 3c1d5a5 (JSON sha256 and filter in the tool's own output):
- split: chronological 70/30 on order_ts, IS 98 / OOS 43.
- v10 (the recorded unfiltered tape) on the OOS 43: total_pnl -0.4008,
  profit_factor 0.9303, pnl_pct -0.4008% on the recorded $100.00 day-0
  paper bankroll, max_drawdown_pct 5.7481% (5.7481 dollars of peak-to-
  trough), 0 band wins because no OOS row sits inside the 0.72-0.83 band.
- all 18 grid rows (edge 2.5/3.0/3.5 x lambda 0.20/0.25/0.30 x band
  [0.72,0.83]/[0.72,0.84]): 0 trades selected, diagnostics outside_band=43
  - the OOS in-band population is EMPTY.
- every grid row and the v10 baseline fail all five criteria; missing
  bases are reported as missing, never as zero, and the parameter-
  invariance note fires because the filters empty the population before any
  parameter can act.

## Why: three measured constraints, ranked

1. POPULATION SIZE. The tape holds 141 measurable Kalshi rows; the 70/30
   split caps the OOS set at 43 - below the >=50 criterion before any
   filter. Lane alpha measured the arithmetic: >=50 OOS total needs 167
   measurable rows; >=50 OOS in-band needs 376-423 (the in-band share is
   ~40%). Current gap: 25 rows to the first, 234-281 to the second.
2. EARLY-EXIT DRAG. 23 exits at -7.22 erase +5.18 of settled profit
   (full-tape profit factor 1.555 settled, <1.0 with exits). Losses
   concentrate in the 0.70-0.75 entry bucket (13 exits, -4.28) and the
   5-10m window (13 exits, -5.14); median exit delay 212s. No tape filter
   recovers this post hoc.
3. BAND MEMBERSHIP. The OOS in-band population is empty (0 of 43). With
   the shrunk edge, shrinkage moves no admission on the recorded
   calibration population (delta 0 at every grid lambda) and cannot move
   the price-based band, so the grid cannot manufacture an OOS in-band set
   from this tape.

## Flow: every measured lever, and its measured yield

The tape cannot grow, and the sweep cannot be re-run honestly without it.
Each candidate lever was measured, not assumed:

- spot_age 1.0s -> 5.0s (mechanism landed at e142bc7, dry value NOT set):
  of the 223 near-misses that carry a cushion_z value in the gate log,
  2 pass cushion_z >= 1.80 - the admits the relaxation can actually
  produce. (281 is the earlier proposal's near-miss count under a
  different definition; 223 is the intersection where cushion_z is
  recorded, per alpha's spotage_pinrisk_interaction.md.)
- book_age 5.0s -> 10.0s (was live 10:17Z pending revert): of the 606
  near-misses in the 5-10s band that carry a cushion_z value, 0 pass it;
  observed book ages ran 0.1-3.9s, below even the old cap, across 155
  cycles with 10 decision changes. (619 is the historical 5-10s
  rejection count under the older definition; 606 is the cushion_z-
  carrying intersection.)
- GATES_SHADOW_MODE (the full-path regime): the Dec 3-4 shadow-era logged
  252 would_block admits and ZERO orders - downstream filters (gate3
  cushion_z, the ML filter, LLM PICK) still block, so shadow mode does
  NOT grow the trade tape. Verdict DO-NOT-RUN (alpha's design, archived).
- cushion_z / pin risk (the binding constraint itself): a SAFETY gate;
  11b forbids relaxing it in any path, so it is not a lever.

- KXGOLD15M/derived-feed case: 19 recent-7d candidates pass pin risk naturally (10.7% of 177), split 9 band-blocked (16-27c) / 10 spot-age-blocked (73-84c, all inside the directive's favorite band); their spot values are DERIVED (gates.py:235 -> binance_feed.spot_price('GOLDUSDT'), tick_bus returns None for GOLD); those candidates are blocked by gate5 BECAUSE the derived REST price arrives 4.9-24.5s stale; admitting them would mean scoring 15-minute gold binaries on prices up to 24.5s old, which is the failure the freshness gate prevents, so they are fail-closed behavior working, not admissible flow wrongly excluded.

The binding constraint is therefore not any single gate: gate3's pin-risk
population rejects ~89% of candidates in the recent window, the only
series whose candidates pass it is the derived-feed KXGOLD15M case above,
and the dry-run relaxation route is closed by measurement rather than by
lack of trying.

## What would change the verdict

- A larger measurable tape: the >=167-row and in-band >=50-row gaps above.
- New recorded fills: currently impossible by lever (this document).
- The markout measurement is live but retention-bounded (book segments
  roll; the pending Hermes retention request would make longer-window
  markouts computable).

This document is the acceptance record for the criteria as written: on the
measured tape, the criteria are not met, the shortfall is three independent
measured constraints, and every available lever is now measured, including
the derived-feed case; the tape cannot grow by any lever this
configuration offers.