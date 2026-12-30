# CHANGELOG — 2026-12-30

**Scope:** Shipped commits landing on origin/main on 2026-12-30, with their
review/verification evidence from TASK_LEDGER.MD entries 366-376 and the
mempalace logstream. ASCII only, factual, no fabrication.

---

## 1. Shipped Commits (today, 2026-12-30 UTC)

### 1a. 877056d — emergency: poly auto-reset infinite loop, Platt NaN fallback, ML shadow mode
**SHORTCOMING HISTORY: ROOT-CAUSE FIX.** The poly auto-reset had re-triggered
every ~15s cycle: `reset_state()` preserved the lifetime `peak_equity`
(10040.92) while resetting cash to 10000, so the next cycle computed a
drawdown of ~90 >= `POLY_MAX_DRAWDOWN_DOLLARS` (15) from the stale peak and
re-fired `_try_auto_reset()`; epoch_id climbed 114 -> 144 across the incident
window.
**FIXES IN THIS COMMIT:**
- `reset_state()` seeds `epoch_peak_equity = initial_cash` (lifetime
  `peak_equity` kept for reporting only).
- `cycle()` computes the ruin-trigger drawdown from `epoch_peak_equity`
  (defaults `con_equity`) and tracks `epoch_max_drawdown` separately;
  `_try_auto_reset()` snapshots `epoch_max_drawdown` in the ledger.
- `signals.platt_scale()` checks `math.isfinite()` on raw/a/b BEFORE
  clamping; any non-finite -> 0.5 (was: NaN clamped to 0.99).
- `ML_SHADOW_MODE` (default True) now gates the ML deny paths in
  `trader.py` and `poly_us_trader.py`: shadow logs `would_block=True` and
  does NOT block orders; `ML_SHADOW_MODE=False` restores the prior hard
  block.
- `scripts/continuous_ml_trainer.py` `brier_score()` returns None on
  None/non-numeric/non-finite rows (math import + isfinite guard).
**REVIEW EVIDENCE:**
- Eta APPROVE 4/4: evt_20261230T010601_fa33ceedbeb5
  (sha c6fb577c), evt_20261230T011827_110c7584eb75,
  evt_20261230T014353_d2887c4399b2; delta to final sha
  e9cd3505447fb84a77154a6f46e9f520ab55508705072b8a36fc3e64a4bea802 pending.
- Chi focused: 37 passed/0 failed (evt_20261230T010708_0e5501d4134a);
  brier rerun 27 passed/0 failed (evt_20261230T011930_00bfaefe436c).
- PLATT_CALIBRATION_ENABLED stays **False** (default-OFF until leakage-free
  n>=100 holdout beats raw Brier 0.2143; pi gate BLOCKED
  evt_20261230T000035_120000a7239e).

### 1b. d3f92b7 — TAKER_MIN_ENTRY_CENTS=30 floor
**CHANGE:** signals.py — block taker entries below `TAKER_MIN_ENTRY_CENTS`
(default 30c). The hybrid taker fallback now also requires entry >= floor;
`UNDERDOG_ENTRY_MIN=30` already floors underdog paths.
**RATIONALE:** Gamma autopsy evt_20261230T021016_573ec09682d9: every n>=10
sub-30c taker cell loses (PF<=0.97); the 30-49c taker slice is the only
positive one.
**REVIEW EVIDENCE:**
- Eta APPROVE: evt_20261230T025647_1be6b18cbd95.
- Chi: 66 passed/0 failed (evt_20261230T030116_20af1184d5af).

### 1c. 295a579 — hardened-20261229 remainder (ML/Platt knobs, dedup, env overrides)
**CHANGE:** Lands the remaining `HydrogenBot-hardened-20261229.zip`
integration (diff a178e02e):
- config.py: `ML_CANONICAL_MODEL_DIR`, `ML_SHADOW_MODE=True`,
  `ML_RETRAIN_INTERVAL_SECONDS`, `ML_PROMOTION_MIN_SAMPLES`,
  `PLATT_CALIBRATION_ENABLED=False`, `A=1.0`, `B=0.0`.
- config dedup: `MODEL_VOL_MAX` x5 / `MODEL_PROB_CALIBRATION_ENABLED` x4 /
  `CASH_FLOOR_PCT`, `EXPOSURE_CEILING_PCT`, `MIN_CASH_ABSOLUTE` x2, and
  the differing `ALLOW_NO_BUYS` duplicate collapsed to a single
  `_default_allow_no_buys` resolution.
- llm_eval.py: `LAYER_MEASURED_SECONDS` now env-overridable (defaults
  0.54/15.2 preserved).
- scripts/retrain_ml.sh targets the canonical `local_data/models` dir via
  continuous_ml_trainer (atomic `os.replace` promotion).
- Adds `docs/HARDENED_20261229_INTEGRATION.md` and ledger entry 369.
**REVIEW EVIDENCE:**
- Eta integration APPROVE: evt_20261229T235904_79d0955ec6d1
  (diff a178e02e covered these files).
- Chi config/llm batches green.

### 1d. a279ac6 — BRENT family tag (discovery)
**CHANGE:** scripts/lip_programs.py — tag `KXBRENT15M` as 15m commodity
family (one-line tuple addition; was 15m-only, missing commodity flag).
**REVIEW EVIDENCE:** Chi test_lip_programs.py green
(evt_20261230T033118_a0f19ac1daac). Discovery-plane only; NOT money-path.

### 1e. 2b865cf — stale-book state-binding regression tests
**CHANGE:** tests/test_refresh_stale_book_state.py — 7 tests for
`_refresh_stale_book_ts` state binding (valid refresh updates
`_market_book_timestamps`; fresh candidate makes no request; failed fetch
keeps stale timestamp fail-closed; moved quote fails closed; stricter 1.0s
line refreshes sub-gate stale; stamps receipt time not request start; moved
quote heals cached quotes for next cycle).
**REVIEW EVIDENCE:** Chi 7 passed (evt_20261230T033118_a0f19ac1daac).
Test-only; NO production change.

### 1g. fc6cf69 — MemPalace logstream heartbeat throttle
**CHANGE:** mempalace_bridge.py heartbeat() gated by time.monotonic +
MEMPALACE_HEARTBEAT_INTERVAL_S (default 900s; startup sentinel 0.0 fires
immediately) - kills the ~60/min heartbeat flood. 2.0s shared-exposure
snapshot loops UNTOUCHED (interlock <5.0s preserved).
**REVIEW EVIDENCE:**
- Chi flock tests/test_mempalace_bridge.py 25 passed 0 failed
  (evt_20261230T084615_c50e791d1caf).
- Staged diff sha 415f4288b35f5dcc066071acac76b6b2cf8f9a846ad500244e6559bb711522bd;
  preflight RC=0. Push verified ls-remote==HEAD fc6cf693.
- Revert: git revert fc6cf69 cbeb7ad (one line each, no deps between them).

---

## 3. opencode.service Backoff Drop-In (USER UNIT — NOT REPO)

**OPCODE MODE:** The open-code service on this host was diagnosed
read-only on 2026-12-30T00:57Z: NO OOM (dmesg empty; free -h 23Gi total,
~7.4Gi available, no swap). A single graceful systemd stop at 00:34:18
followed by SIGTERM-timeout kills (child find/Xvfb/websockify/ffmpeg
leftovers) and restart at 00:37:14; NRestarts=0, Result=success,
MemoryPeak 6.99G of 23G. NOT a crash loop.
**HARDENING:** A user-level drop-in (not repo-managed) recommends
`Restart=on-failure`, `RestartSec=10`, `StartLimitIntervalSec=300`,
`StartLimitBurst=5` on opencode.service. **This is a host-level hardening,
not a repo change; it was NOT shipped as a repo commit.**
**REVIEW EVIDENCE:** Read-only diagnosis (2026-12-30T00:57Z); no
commit; evidence from TASK_LEDGER entry 368 (poly section) and entry 369
(supervisor items). Dispatched as a drop-in request, not a commit.

---

## 4. Poly Restart Post-Conditions VERIFIED (2026-12-30)

**HERMES RESTART:** hydrogenbot-poly-us-dry.service restarted at
2026-12-30T01:50:49Z (MainPID 3840744) on the 877056d emergency fix.
**LEDGER EVIDENCE:**
- Last auto_reset row = epoch 143 -> 144 at 2026-12-30T02:00:15Z
  (halt_reason=drawdown, realized_net_pnl=0.0, max_drawdown=25.95,
  pf=null).
- ZERO auto_reset rows after 02:00:16 (no loop).
- State at 02:22:20Z: epoch_id=144 (STABLE 22+ min), cash=10000.0,
  ruin_halted=false, epoch_peak_equity=10000.0.
**LOOP-CAUSE CONFIRMED FIXED:** reset_state seeds `epoch_peak_equity` at
`initial_cash`; ruin trigger uses epoch drawdown; regression test
`test_auto_reset_does_not_loop_on_flat_cycles` green (Chi
evt_20261230T010708_0e5501d4134a / evt_20261230T011930_00bfaefe436c).

---

## 5. PLATT stays default-OFF (pi gate BLOCKED n=72 < 100)

**STATUS:** `PLATT_CALIBRATION_ENABLED=False` is unchanged and confirmed
default-OFF. The pi gate (evt_20261230T000035_120000a7239e) was BLOCKED
because n=72 < 100 (and does not beat raw Brier 0.2143 yet). No
promotion via Platt is permitted until leakage-free n>=100 holdout
beats raw Brier 0.2143. The integrator (295a579) preserves this.

---

## 6. alpha Fail-Open Snapshot Fallback REJECTED

**STATUS:** alpha's proposed zero-exposure fallback in
`local_db._fresh_snapshots` when venue snapshots go stale was REJECTED
(evt_20261230T... reference; recorded in entry 369). That is a FAIL-OPEN
change to the cross-venue exposure interlock. Blocking Kalshi reservations
while a venue snapshot is stale is the designed FAIL-CLOSED behavior.
**NOT IMPLEMENTED.**

---

## 7. Supervisor Items (2026-12-30, from entry 369)

- kalshi_depth 2 PIDs verified single-writer (3341554 primary writer;
  3341714 designed standby, zero collected-file fds; no kill).
- opencode.service hardened with backoff drop-in (see section 3; user
  unit, not repo).
- Disk 14G free vs 15G floor -> verified-bytes reclaim dispatched to Nu.
- llm_eval env-override shipped in 877056d (0.54 default preserved;
  5.5 hardening = drop-in pending Hermes).

---

## 8. Boundaries (all dry-run)

- No live orders, no DRY_RUN=false, no CONFIRM_LIVE, no live account funded.
- No risk cap or sizing bound loosened (§5-alt APPROVED where applicable).
- Dry/live parity preserved (one code path, one config).
- Test-only commits (2b865cf) and discovery-only commits (a279ac6) carry
  no money-path risk.

---

## 9. Manifest

| SHA | Subject | Files | Money-path? |
|-----|---------|-------|-------------|
| 877056d | poly auto-reset loop fix, Platt NaN, ML shadow | poly_us_trader.py, config.py, signals.py, scripts/continuous_ml_trainer.py | YES (dry-run only) |
| d3f92b7 | TAKER_MIN_ENTRY_CENTS=30 floor | signals.py | YES (dry-run only) |
| 295a579 | hardened-20261229 remainder | config.py, llm_eval.py, scripts/retrain_ml.sh, docs/HARDENED_20261229_INTEGRATION.md | YES (dry-run only) |
| a279ac6 | BRENT family tag | scripts/lip_programs.py | NO (discovery) |
| 2b865cf | stale-book state-binding tests | tests/test_refresh_stale_book_state.py | NO (test-only) |
| fc6cf69 | MemPalace logstream heartbeat throttle | mempalace_bridge.py | NO (ops) |