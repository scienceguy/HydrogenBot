# 25-cycle funnel × momentum-floor A/B — HEAD 5a0116e, 2026-12-17

Method: scratch worktree /tmp/opencode/momentum-scratch (detached at origin/main 5a0116e),
KALSHI_MODE=momentum_maker, DRY_RUN=true, KALSHI_CONFIRM_LIVE=false, creds by reference
from /etc/hydrogenbot/kalshi.env (no secrets echoed). Two 25-cycle runs, --cycle-limit 25
--debug, isolated MAKER_MOMENTUM_MIN_SLOPE as the only variable. Live units untouched and
cycling (kalshi unit at cycle ~154k, verified before/after; scratch run log archived).

## Head-to-head (25 cycles each)

| metric | slope=+0.50 (baseline) | slope=+0.05 (tuned) |
|---|---|---|
| cycles | 25 | 25 |
| per-bracket PASS lines at INFO | 7 | 19 |
| reached Bracket eval | 0 | 0 |
| NET-POSITIVE | 0 | 0 |
| admitted (is_trade) | 0 | 0 |
| momentum-gate hits | 0 | 1 |
| dry-run paper PnL | +0.0% every cycle | +0.0% every cycle |
| unique tickers reaching any MAKER gate | 0 | 3 |

Baseline reason classes: 6× Early-window (1.1–4.1min remaining), 1× invalid book.
Tuned reason classes: 9× Late-window (11.2–13.6min), 1× momentum +0.00<+0.05,
2× MAKER missing/invalid spot/strike, 1× locked book, 1× invalid book.

## Reading (honest)

1. **Lowering the floor 10× moved brackets PAST the momentum gate but did not admit any.**
   admitted stayed 0 in both runs. The momentum floor is a real filter — at 0.05, three
   tickers cleared it — but it is NOT the binding constraint for admission.
2. **The binding filter is the entry window.** 6/7 baseline rejections were Early (the
   market was 1.1–4.1min into a 15m window, below ENTRY_WINDOW_START_MIN=6) and 9/19
   tuned rejections were Late (>11min, past ENTRY_WINDOW_END_MIN=11). Both runs landed
   outside the window on the cycles that produced brackets at all.
3. **PnL floor intact in both runs** (+0.0% all 25 cycles, each run) — the tuning is
   dry-safe, but admits nothing, so there is nothing to break.
4. Run-to-run variance is material (7 vs 19 PASS lines; 0 vs 3 MAKER gate reaches) — a
   single 25-cycle window is not a distribution. Chi's 60-cycle A/B got 0/34; Xi's
   census reconciles those as small-sample, not different ceilings.

## Verdict per Hermes's question

**Momentum-gate tuning does NOT move admitted above 0.** The knob is correctly set to
0.05 for symmetry with EXIT_MOMENTUM_DECAY_THRESHOLD (a defensible change: the current
0.5 floor rejects flat-bid brackets by construction and had never been exercised in
anger — see docs/MOMENTUM_FLOOR_REVIEW.md), but it is not the admission constraint.

Next measurement must target the entry window: the timing gate killed 15/26 observed
rejections across both runs. Recommend the lane's next funnel run hold the floor at
0.05 and sweep ENTRY_WINDOW_START_MIN/END_MIN instead.

## Observability shipped with this round (code)

poly_us_trader.py evaluate_opportunity(): 6 silent `return None` paths now emit
`BRACKET_REJECT class=<class> slug=<slug>` at DEBUG — the 4 classes Xi's census could
not see (unmodelled_no_spot_strike, no_outcome_prices, parse_error_outcome_prices,
bad_price_value, no_candidates, entry_gates). Log-only: no gate, sizing or risk change.
Test: tests/test_poly_us_trader.py::test_evaluate_opportunity_silent_rejects_are_logged
(mutation-pinned on class= line presence). verify_source/compiles/undefined: all clean.
