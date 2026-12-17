# PolyUS silent-rejection observability — shipped fix verified + INFO promotion case

Lane: momentum · date 2026-12-17 · status: measurement only, no production change.

## What shipped vs what the tape shows

- af5175f added 6 `BRACKET_REJECT class=<class> slug=<slug>` DEBUG lines at the
  silent `return None` paths in `poly_us_trader.py evaluate_opportunity()` — closing
  the blind spot Xi's census found (cyc12/14/15/22).
- PolyUS unit restarted 06:19:22Z with that HEAD. Tape since restart:
  **0 BRACKET_REJECT lines, 0 DEBUG lines**.
- Root cause found: `poly_us_trader.py:4648` hardcodes `level=logging.INFO` in
  `logging.basicConfig(...)`, **ignoring `LOG_LEVEL` env**. The shipped DEBUG lines
  are structurally invisible on the production tape, not merely off by default.

## Verification run (scratch, DEBUG forced, one dry cycle)

Worktree /tmp/opencode/poly-observe at origin/main 84e60e7, scratch-only edit
`level=logging.INFO -> DEBUG` in that same basicConfig (not committed, not
production), one `--once --dry` cycle, public data only.

Result: **195 BRACKET_REJECT lines, 195 unique slugs** (no duplication — one line
per rejected bracket, so the class share is a true bracket count, unlike the
Kalshi final-minute re-eval spam).

| class | lines | unique slugs | share |
|---|---|---|---|
| unmodelled_no_spot_strike | 176 | 176 | 90.3% |
| no_candidates | 12 | 12 | 6.2% |
| entry_gates | 7 | 7 | 3.6% |

Available Markets this cycle: 2,287 → 8.5% of considered markets were rejected by
these three paths alone.

## What this reveals

1. **The observability fix works.** 195 lines / 195 unique brackets in one cycle;
   the 4 silent-rejection blind spot is closed *when the level allows it*.
2. **The dominant hidden class is structural, not timing:** 176/195 = 90%
   `unmodelled_no_spot_strike` — crypto range/up-down brackets with no strike/spot
   mapping. This matches the Kalshi-side "MAKER missing or invalid spot/strike"
   class (11% of its tape). Market discovery spends cycles on brackets that cannot
   be priced. This is now the largest measured loss class on the PolyUS tape.
3. **The actionable class is small and named:** 7 `entry_gates` brackets
   (XRP up-down 1h, BTC above-hour 45500/45900, ETH above-hour 1435) and 12
   `no_candidates` brackets. These are the brackets a tuning lane should look at,
   not the 176 unpriceable ones.

## Tier-1 proposal (for Hermes, no code from this lane)

Production tape currently cannot see the fix because basicConfig pins INFO.
Two options, in preference order:

**Option A (preferred): per-class INFO summary each cycle.** One line per class:
`BRACKET_REJECT_SUMMARY class=<class> n=<count> unique=<count>` — ≤6 lines/cycle,
census-readable, no spam. Keep the per-bracket DEBUG lines for deep dives. This is
the cheap version of ledger 223's INFO promotion, with the volume problem solved.

**Option B: promote the 6 per-bracket lines to log.info.** Direct mirror of the
Kalshi INFO promotion. Cost: ~195 lines/cycle (13 lines/sec at a 15s cycle) —
readable but noisy; the 176 unmodelled lines would dominate the tape.

Also worth a separate, tiny observability change if Option A/B is ever needed at
DEBUG in production: make `logging.basicConfig(level=...)` honor `config.LOG_LEVEL`
instead of hardcoding INFO (one-line change, observability-only, no gate).

**Lane recommendation:** Option A, then a lane dedicated to the unmodelled class
(spot/strike feed coverage for the crypto range/up-down families) — that is where
90% of the hidden rejections live, and it is a structural fix, not a threshold one.

## Evidence locations

- Scratch log: /tmp/opencode/poly-observe/scratch/poly_debug_cycle.log
- Shipped fix: af5175f (poly_us_trader.py + test).
- This doc: docs/POLY_US_OBSERVABILITY_VERIFICATION.md.
