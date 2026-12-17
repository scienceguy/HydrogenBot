# Entry-Window A/B — START_MIN 6→4 (Early boundary sweep)

Lane: momentum · method: 2× 25-cycle scratch DRY_RUN runs, detached worktree
/tmp/opencode/ew-sweep at origin/main 54d6d75, KALSHI_MODE=momentum_maker,
DRY_RUN=true, KALSHI_CONFIRM_LIVE=false, creds by reference from
/etc/hydrogenbot/kalshi.env (never echoed). Only `ENTRY_WINDOW_START_MIN` varied.
Both runs observed the **same live market session** (the 05:15-ET bracket, 10:07–10:14 UTC,
3 minutes apart) — which makes this more A/B-like than two independent samples.
Live units untouched (cycle 155k verified); no bound changed.

## Head-to-head

| metric | START=6 (control) | START=4 (tuned) |
|---|---|---|
| cycles | 25 | 25 |
| Trades | 0 | 0 |
| admitted | 0 | 0 |
| Bracket evals | 2 | 0 |
| NET-POSITIVE evals | 2 (+10.14c, +13.76c) | 0 |
| Early kills | 6 (mean 4.83 min-in) | **0** |
| Late kills | 0 | 15 (14 at 13min-in, unique=2) |
| dry PnL | +0.0% ×25 | +0.0% ×25 |

## What the runs show

1. **The change works mechanically.** START=4 eliminates the Early class entirely
   (6→0) — brackets at 4–5 min in now pass the window gate into the downstream gates.
2. **It does not produce admissions.** Trades=0 in both; the tuned run's brackets
   that survived the window died at *other* gates (invalid book, Late re-kill at
   13 min in) or were never reachable.
3. **One-bracket near-miss, instructive and honest:** the control run's two
   NET-POSITIVE evals were `KXBNB15M-…0515-15` at 83c (P(win) 93.6%/97.3%, edge
   +10.14c/+13.76c) — and that same bracket was killed by **invalid book**, not the
   window. Three minutes later, in the tuned run, the same bracket traded 99c
   (converged; edge gone). So the window change is inert where the eval lived, and
   the opportunity decayed on its own.

## Verdict: **KEEP ENTRY_WINDOW_START_MIN = 6** (do not loosen to 4)

The Early boundary costs nothing measurable *for admission*: 6 brackets per 25
cycles were window-killed, and none of them were net-positive trades in that band
(the one positive bracket in the session was killed downstream of the window). The
control's sample also reproduces the census: the dominant costs remain invalid book
(7%), spot/strike-missing (11%) and the momentum floor (4%) — structural, not
timing. Loosening the window earlier lets un-evaluated brackets into the pipeline
two minutes sooner, into a market whose price has not yet settled — and the tape
shows no evidence that converts to fills.

**Confidence: low-medium on n=2 sessions per arm.** This is a one-session A/B;
the honest statement is "no measurable difference, defaults retained," not "measured
and rejected." If Hermes wants a decisive Early-boundary answer, the next round
needs ≥10 sessions per arm or a tape replay, not more single-session sweep runs —
that is a lane-scope decision, not a coding one.

## What this round does not do

No bound change (KEEP 6). No production code touched. Scratch worktree remains at
/tmp/opencode/ew-sweep for audit; artifacts and this doc are the deliverable.