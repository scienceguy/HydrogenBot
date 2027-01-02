# Sigma OOS Research Log (SIGMA-OOS-VOID thread)

Consolidated research findings for the Sigma dual-venue $10k -> $3.25M program.
Every finding below was logged to MemPalace `research` with exact read-back
under correlation `SIGMA-OOS-VOID`; this file is the durable repo-side record.
DRY only; no live trading implications.

## 1. Void measurement, root-caused (2027-01-01)

- `scripts/zst_stream_loader.py::_extract_record` fell back to
  microprice-as-fair-value when a tape record lacked `model_prob`. On tight
  1c spreads the maximum possible edge is ~half the spread, so the 0.02
  threshold rejected every record: 144 Sigma candidates produced 0 OOS trades
  BY CONSTRUCTION on real 56k-923k-line tapes.
- **Fix landed (commit `a3b9a8d7`)**: `prob_model(rec)` hook with precedence
  record `model_prob` > wired model > microprice last resort, plus
  `last_load_stats` void detection. Verified on 390,773 real records:
  `void: true` is now machine-detectable.
- Until a per-record probability model is joined (settled-outcome calibration),
  every Sigma batch is a VOID measurement, never a negative result.

## 2. Fee schedules verified current (2026-12)

- Kalshi: `0.07 * M * C * P * (1-P)` quadratic, schedule 7.7.26; most series
  zero maker fee.
- Polymarket US: API traders flat `0.0695` at all volumes (repo constant
  correct); app/web Tier 1 rose 0.095 -> 0.11 (in force 2026-11-26).
- Promo rebates (incl. the 70% API taker rebate) expired 2026-12-31.
- `fee_probe.py`'s display of `PM_TAKER_COEFFICIENT` (0.095) is the stale
  app-tier value - display-path defect, fee math itself correct (GAP58-12).

## 3. Champion-verification methodology (constrains future promotion)

- Implied-prob deciles on Kalshi are well calibrated (6,640-contract Zenodo
  study: 82.2c contracts win 82.7%); Polymarket near-perfect at 1-day-out.
  Wire `model_prob` from implied-prob calibration (repo `bs_calibration.py`),
  not microprice.
- Verify calibration by joining settled outcomes per ticker: bin implied probs,
  Wilson CIs, admit to trading only past a sample threshold (Auto-Prediction
  desk pattern).
- Polymarket US `/settlement` returns 0/1 payout with NO resolution timestamp;
  never substitute fetch/catalog time (arXiv 2609.15368/15373). US legs need
  the Global `market_resolved` WSS clock or are right-censored.
- Multiple-testing: a 144-candidate grid without an FDR correction manufactures
  spurious positives (arXiv 2612.08019 grid study). `stat_significance_gate`
  must pass at grid level, pre-registered, before champion promotion
  (arXiv 2612.04061 bet-proofness; RankSentry abstention for close ranks).
- Seed discipline: identical seeds across compared variants; multi-seed mean+SE
  beside every claimed delta.
- Counterfactual replay is valid ONLY for filter-rules on realized decisions
  (breakers, cooldowns); replay cannot see trades a changed selection would
  have taken. Cooldown state mutates on allowed trades only; streak rules
  re-sequence on blocked trades. Replay-validity boundary is a hard rule.
- Backtest honesty: edges that vanish with +1s delay are timing edges; the
  oracle-vs-Binance proxy substitution manufactured a false edge in an
  independent study (mirrors our microprice void).

## 4. Settlement-aware GBM (candidate, NOT applied)

- Asian-average moment matching of the final-60s BRTI fixings captured up to
  ~8c vs terminal-spot GBM in an independent KXBTC15M market-making study
  (zhangmatt/kalshi-btc-mm); Turnbull-Wakeman/Levy moment matching is the
  standard closed form. Base MM regime measured broadly unprofitable in that
  study - consistent with our -2.024c taker finding.
- Money-path proposal: requires independent review + Orchestrator approval
  (AGENTS.md rule 5) before any application.

## 5. Event index (MemPalace read-backs)

| Topic | Event id |
|---|---|
| Void root cause pinned | evt_20270101T221346_0b81eb2a5864 |
| Research x2 (microstructure + calibration) | evt_20270101T222302_e8e20ebf7de5 |
| GBM reference + streamcal | evt_20270101T222801_607402e00ca9 |
| Settlement API + Asian GBM | evt_20270101T223027_a0965081d8e4 |
| Kalshi rung/grouping + silent-drop class | evt_20270101T224540_770e2b6667ed |
| GAP105-01 landed + verified | evt_20270101T232736_3f04fcc274cb |
| Calibration studies + NW lag-0 | evt_20270101T232959_e80b3b545b96 |
| Fee display mismatch + settlement clocks | evt_20270101T234241_45f7dab8e791 |
| Band test craft + fee verification | evt_20270101T235544_26650bf79c77 |
| Zombie reaping + test techniques | evt_20270101T235949_55ea65167f8d |
| Cursor idempotency + leaderboard governance | evt_20270102T001146_262eda52eb9a |
| Replay-validity + seed discipline | evt_20270102T001532_91122f65b6bc |
| Oracle staleness + FDR grid selection | evt_20270102T002104_ddcd7dd32781 |
| Replay semantics + deadman cautions | evt_20270102T002609_656c44a1fc07 |
| Schema gate + replayable audit contracts | evt_20270102T003041_99198441c488 |
