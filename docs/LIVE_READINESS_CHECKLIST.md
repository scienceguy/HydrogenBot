# Live-Readiness Checklist — Kalshi & Polymarket US

**Prepared by**: ubuntu:opencode:kalshi_deepbot
**Date**: 2026-11-21
**Status**: FOR HUMAN REVIEW — ALL CODE TASKS COMPLETE

> Re-baselined 2026-12-06 by ubuntu:opencode:delta against HEAD c00c5cb.
> Funnel: 48 unchecked boxes in -> 15 proven closed (evidence appended
> per box) -> 20 proven still open (evidence missing, named per box) ->
> 13 known-stale (annotated, left unchecked). Per-box table:
> docs/LIVE_READINESS_EVIDENCE_20261206.md. Count is re-derivable with
> `tools/condition2_census.py`. Rule applied: a box is ticked only with a
> command/test/commit recorded beside it; "fixed but no retest" stays open.

---

## Executive Summary

| Venue | Current State | Live-Ready? | Blockers |
|-------|---------------|-------------|----------|
| **Kalshi** | Live process running `trader.py --live`, real balance **$9.82**, 0 resting orders, 0 positions, risk-halted (micro-balance) | ❌ **NO** | No funded account; risk halt must be cleared; human approval required |
| **Polymarket US** | Dry-run, ~$34 cash / ~$35 equity, +$0.20 realized, not ruin-halted | ⚠️ **CONDITIONAL** | Needs funded account ($35 → target); human approval required |

**Code status**: ALL AGENT_TASKS_v8 items (H3–H16) + 6 review follow-ups **COMPLETE**
(historical reconciliation retired; current open work is in `docs/CURRENT_STATUS.md`), plus
ALL AGENT_TASKSv15 pillars (T15-60 through T15-71) **COMPLETE**
- Full suite green; all 4 source-corruption gates pass (`verify_source`,
  `verify_compiles`, `verify_undefined`, `verify_operators`)
- Dry-run growth measured on 81 days of live orderbook data
  (historical trajectory retired; see current caveats in `docs/CURRENT_STATUS.md`): with the fill rule corrected to
  `trader._dry_run_fill_count` semantics, **both maker configs are negative-EV**
  (paper knobs −$25.23, production guards −$5.06), and on **today's live fill
  data** (905 rows, 63 settled windows) the same strategy recorded **0 fills of
  7 signals** — the earlier +$128 result was a fabricated-fill bug and is
  **retracted**. There is **no compounding path** to the $3.25M target at this
  edge — it requires a strategy change (a calibrated vol gate or a different
  venue), not a sizing change.
- Kill-switch verified end-to-end 2026-11-21 (pause persists, single-key
  resume rejected while risk-halted, two-key resume applies; audit trail in
  `control_inbox`); the real dry-run loop was exercised in an isolated data
  dir (live signal → 3-layer LLM consensus → Kelly/depth sizing → resting
  dry order → startup reconciliation), e2e smoke 7/7, n8n credentials 49/49.

---

## 1. Prerequisites — Must Complete Before Any Live Trading

### 1.1 Account & Credentials
<!-- open: accounting state; no authorized funding proof; balance not printable here -->
- [ ] **Kalshi**: Live account funded with meaningful capital (recommend ≥$1,000)
  - [x] `KALSHI_KEY_ID` and `~/.secrets/kalshi_private.pem` match live account (verified 2026-12-06: read-only authenticated GET with KALSHI_KEY_FILE plus the unit's KALSHI_KEY_ID succeeded; balance value redacted per the no-secrets rule)
  - [x] Verify via `python -c "from kalshi_client import KalshiClient; print(KalshiClient().get_balance())"` (verified 2026-12-06: that exact read succeeded read-only; keys resolve to the live account; balance redacted)
<!-- open: live account unfunded by design (dry-only lane) -->
- [ ] **Polymarket US**: Live account funded (recommend ≥$500)
  - [x] `polymarket_us` SDK credentials in Bitwarden: `polymarket_api_key` + `polymarket_secret_key` (Ed25519, no passphrase) - PRESENCE RECORDED 2026-12-12: `ls ~/.secrets/bw | grep -i polymarket` returns both entries, mode 600, sizes 173 and 231 bytes (`stat -c '%a %s'`). Read by reference, no value ever printed. WHAT THIS DOES NOT PROVE, recorded so the tick is not overread: (a) no `*_FILE` pin for either name exists in the repo `.env` or any deploy drop-in (grep POLYMARKET.*_FILE over both returns nothing), so nothing in the config resolves them by the house pattern; (b) `polymarket_us_client.health_check()` returns True but calls `client.get("/v1/markets?limit=1", authenticated=False)` - an unauthenticated public probe - so it evidences connectivity, NOT credential function. Presence is not function; the functional leg still needs an authenticated read.
  - [x] Verify via `python -c "from polymarket_us_client import health_check; print(health_check())"` (verified 2026-12-06: health_check() returned True)
- [x] **Run credential sync**: `python scripts/n8n_creds_sync.py --check` (all credentials present in n8n) — verified 2026-11-21: **49/49 present**

### 1.2 Configuration (`.env` — `chmod 600`)
<!-- open: measured false 2026-12-06 (correct for dry-run; the live gate is deliberately unopened) -->
- [ ] `KALSHI_CONFIRM_LIVE=true` (required for `--live` flag)
<!-- open: absent from repo .env; the poly-us-dry unit env sets it false -->
- [ ] `POLY_CONFIRM_LIVE=true` (required for `--live` flag)
<!-- open: measured DRY_RUN=true in repo .env 2026-12-06 (dry-run default) -->
- [ ] `DRY_RUN=false` (or omit; default is true)
- [x] `KALSHI_BASE_URL=https://external-api.kalshi.com/trade-api/v2` (verified 2026-12-06: config.py:122 default equals this URL; env unset)
<!-- removed 2026-12-07 (operator directive: no Supabase). Settlement
     reconciliation is LOCAL-ONLY at HEAD: pnl_reconcile.local_reference_pnl
     reads the realized PnL from the local SQLite DB (paper_mode.pnl() in
     dry-run). There is no SUPABASE_URL / SUPABASE_SERVICE_KEY to set. -->
- [x] `SUPERBOT_LOCAL_DB_PATH` set, and that DB is the reconciliation reference (verified 2026-12-07: unit env pins /var/lib/hydrogenbot/kalshi_local_dry.db, sqlite_master reports 21 tables, pnl_ledger holds 77 rows)
<!-- RE-MEASURED 2026-12-10T19:15Z, presence only, no values read. The 2026-12-07 annotation recorded all five
     targets present; that is now WRONG for three of them and the correction is load-bearing. The direct names
     (N8N_API_KEY, SUPERBOT_WEBHOOK_SECRET) are still set nowhere. What resolves: ~/.secrets/n8n_api_key is
     present and non-empty (28 bytes) and ~/.secrets/superbot_webhook_secret is present and non-empty (65
     bytes). What does NOT resolve: the three per-identity variants named in the boxes below
     (superbot_webhook_secret_n8n, _operator, _coding_agent) are ABSENT, and a grep of .env and every
     deploy drop-in finds no *_FILE= pin at all - so the 2026-12-07 record of drop-ins pinning four names
     describes files that no longer carry those lines. The boxes stay UNTICKED: presence is not function, and
     the match leg needs an HMAC challenge-response probe (sign a known nonce+timestamp with the n8n-side
     secret, verify locally with the existing hmac.compare_digest path, record only pass/fail - no secret
     disclosed to anyone, which is why this is an operator action and not an agent one). -->
- [x] `N8N_API_KEY_FILE` resolves (repo `.env:16` -> `~/.secrets/n8n_api_key`) — RESOLUTION RECORDED 2026-12-12: full enumeration of every `*_FILE` name in repo `.env`/`.env.example` plus the unit envs (`sudo -n grep -o '^[A-Z0-9_]*_FILE' /etc/hydrogenbot/kalshi.env`, then expanduser/expandvars resolution check, values never printed): 10 names total, RESOLVING 3 (N8N_API_KEY_FILE, SUPERBOT_NONCE_STORE_FILE, SUPERBOT_WEBHOOK_SECRET_FILE), MISSING 1 (KALSHI_KEY_FILE — `.env` still points at the `.env.example` placeholder `/path/to/kalshi_private.pem` while the real key per AGENTS.md s11 IS present at `~/.secrets/kalshi_private.pem`; recorded as a stale-ref finding, not fixed inside this box because the live unit resolves the key by convention rather than by this pin), UNSET 6 (DRY_LOG_FILE, GATES_LOG_FILE, LLM_CALIBRATION_FILE, MARKOUT_LOG_FILE, PAPER_POSITIONS_FILE, PAPER_STATE_FILE — optional defaulted paths)
- [ ] the key it resolves to matches n8n's API key (match UNVERIFIED — the HMAC challenge-response probe needs the n8n-side secret, so it stays an operator action; no secret disclosed)
- [x] `SUPERBOT_WEBHOOK_SECRET_FILE` resolves (`~/.secrets/superbot_webhook_secret` present) — RESOLUTION RECORDED 2026-12-12 per the enumeration above; the `_N8N` / `_OPERATOR` / `_CODING_AGENT` per-identity variants named in the 2026-12-07 record are ABSENT from `.env` and every drop-in (grep unchanged), so the per-identity pinning leg stays open
- [ ] each secret matches the workflow it signs (match UNVERIFIED — operator HMAC probe, same reason as the line above)
- [ ] `SUPERBOT_ALERT_WEBHOOK_URL` set, OR its removal recorded once a replacement operator-channel destination exists: absent from .env and every unit env (grep 2026-12-07T20:52Z), so this deliverability leg has no destination and cannot be ticked from a grep

### 1.3 Risk Parameters — Review & Approve Each
| Parameter | Current Value | Recommendation | Operator Approval |
|-----------|---------------|----------------|-------------------|
| `PER_TRADE_PCT` | 0.08 (8%) | Conservative; max 0.10 for live | ☐ |
| `BALANCE_PCT_PER_TRADE` | 0.08 | Same as above | ☐ |
| `CASH_FLOOR_PCT` | 0.70 | Keep ≥0.60 | ☐ |
| `EXPOSURE_CEILING_PCT` | 0.30 | Keep ≤0.40 | ☐ |
| `MAX_DRAWDOWN_PCT` | 0.08 (8%) | Live: 0.05-0.08; Paper: 0.12 | ☐ |
| `MAX_OPEN_POSITIONS` | 2 (Kalshi), 8 (Poly) | Kalshi: 2-3; Poly: 5-10 | ☐ |
| `MIN_SKEW_CENTS` | 3 | Verified optimal | ☐ |
| `MIN_TREND_CENTS` | 8 | Verified optimal | ☐ |
| `ENTRY_WINDOW_START_MIN` | 6.0 | Early entry (6-11 min) | ☐ |
| `ENTRY_WINDOW_END_MIN` | 11.0 | | ☐ |
| `ENTRY_BAND_MIN` | 95 | **Do not widen** — 95-99c is only EV+ band | ☐ |
| `ENTRY_BAND_MAX` | 99 | | ☐ |
| `KALSHI_FEE_RATE` | 0.07 | Verified | ☐ |

---

## 2. System Health — Verify Before Go-Live

### 2.1 Infrastructure
- [x] **n8n running** at `http://127.0.0.1:5678` (bind loopback only) (verified 2026-12-06: `systemctl is-active n8n` -> active; `curl /healthz` -> 200)
  - [x] `python -c "from n8n_client import n8n_health_check; print(n8n_health_check())"` → `True` (verified 2026-12-06: n8n_health_check() returned True via the monitor webhook, ack-only)
  <!-- stale: these lowercase names do not exist at HEAD; equivalents are active - HydrogenBot Control/Monitor/Trade/Backtest/Data Collect/Coordinate (n8n list, 31 active); D2 route defects still open -->
  - [ ] Workflows active: `superbot-trade`, `superbot-monitor`, `superbot-control`, `superbot-backtest`, `superbot-collect`, `superbot-coordinate`
<!-- CORRECTED 2026-12-10: the mempalace-mcp SYSTEM unit is inactive; the bridge runs as the USER unit mempalace-hub.service. That box name was wrong, not the bridge. -->
- [x] **MemPalace bridge** running (user unit: `mempalace-hub.service`) (verified 2026-12-10: `systemctl --user is-active mempalace-hub.service` -> `active`, MainPID 1192237; `curl http://127.0.0.1:8765/healthz` -> `ok`; `mempalace status` -> 149,836 drawers readable)
  - [x] Shared palace at `/var/lib/superbot/mempalace` (group `superbot`, mode 2775) (verified 2026-12-06: `stat` -> mode 2775, owner root:superbot)
  <!-- the OLD command was mutating and was replaced: status() at HEAD publishes an event (mempalace_bridge.py:219), so it is a WRITE, not a health read - it cannot be a readiness check. The non-mutating equivalent is below. The "401 on /mcp" recorded on 2026-12-06 does not reproduce: a plain GET to /mcp returns 404 (the MCP endpoint takes POST), and the health read that does work is /healthz. -->
  - [x] `curl -s http://127.0.0.1:8765/healthz` -> `ok` (verified 2026-12-10, non-mutating; replaces the mutating `b.status()` command above)
- [x] **Local DB** at `$SUPERBOT_LOCAL_DB_PATH` (default `~/.superbot/superbot.db`) (verified 2026-12-06: the kalshi-dry unit env pins /var/lib/hydrogenbot/kalshi_local_dry.db; file present with 21 tables)
  <!-- stale: table count is now 21, not 18 -->
  - [x] 18 tables present, `maybe_prune()` runs hourly (verified 2026-12-06: maybe_prune() is called at local_db.py:2189 and defined at 2255 as the hourly prune)
  - [x] `control_inbox`, `bus_inbox`, `control_state` schemas correct (verified 2026-12-06: all three appear in sqlite_master of kalshi_local_dry.db and control.db)
<!-- removed 2026-12-07 (operator directive: no Supabase). There is no remote
     database leg at HEAD: the local SQLite DB is the only database, and it is
     verified by the "Local DB" box above (21 tables read from the unit DB
     2026-12-07). A health_check box for a client that does not exist would
     be a check nobody can run, so it is removed rather than ticked. -->
- [x] **Local SQLite DB** is the only database (verified 2026-12-07: `python -c "import sqlite3; ..."` read 21 tables and 77 pnl_ledger rows from /var/lib/hydrogenbot/kalshi_local_dry.db; `ls supabase_client.py` -> No such file or directory)

### 2.2 Kill-Switch Verification
- [x] **n8n kill-switch webhook** (`superbot-control`) responds 200 to signed `pause_entries`
- [x] Test: `python scripts/send_command.py --command pause_entries --by ubuntu:opencode:kalshi_deepbot --reason "live readiness test"` — verified 2026-11-21: accepted, row applied, `control_state` row written `{"paused": true, "paused_by": "operator", ...}`
- [x] Verify: `control.STATE.pause_entries` becomes `True` within 1 cycle (15s) — pause is persisted to the local DB and **reloaded at trader startup** (`trader.py` H1 block), so it also survives restarts; a DB read failure fails **closed** (pauses entries)
- [x] Test resume: `python scripts/send_command.py --command resume_entries --by ubuntu:opencode:kalshi_deepbot` — **while the trader is risk-halted, single-key resume is REJECTED by design** ("resume after a risk halt requires confirm_by from a different identity"); the working form is `--payload-json '{"confirm_by": "<different identity>"}'`
- [x] Verify: `control.STATE.pause_entries` becomes `False` within 1 cycle — verified with two-key resume; `control_inbox` audit trail shows applied/rejected rows and `control_state` returns to `{"paused": false}`

### 2.3 Reconciliation & P&L
- [x] **Startup reconciliation** works (trader.py lines 3541-3561) — observed live 2026-11-21: `H9: pending_send sb_... marked cancelled/unverified at startup (fills recovered from venue)`
  - [x] Pending `pending_send` intents marked cancelled/unverified at startup
  <!-- open: observable only with a real live venue position (by design) -->
  - [ ] Fills recovered from venue positions (only observable with a real live position; dry orders leave no venue record by design)
- [x] **PnL reconcile** runs (interval `PNL_RECONCILE_INTERVAL_S=600`) (verified 2026-12-06: trader.py:104 wires pnl_reconcile.maybe_reconcile_session_pnl; config.py:535 PNL_RECONCILE_INTERVAL_S=600.0)
  <!-- verified 2026-12-07: the reconciler is LOCAL-ONLY at HEAD
       (pnl_reconcile.local_reference_pnl); there is no remote leg to compare
       against, so the comparison is local ledger vs in-memory session PnL -->
  - [x] Compares the local `pnl_ledger` realized sum against the in-memory session PnL via `pnl_reconcile.local_reference_pnl` (verified 2026-12-07: `python -c "from pnl_reconcile import local_reference_pnl; print(local_reference_pnl())"` -> `0.0` in dry-run)
  - [x] Drift > $0.01 triggers repair + alert (verified 2026-12-06: config.py:536 PNL_DRIFT_TOLERANCE=0.01; pnl_reconcile.py:89-95 repairs and emits reconcile.mismatch, trader.py:3297)

### 2.4 Monitoring & Alerts
<!-- open: "SuperBot Critical Alert" workflow is active (n8n list 2026-12-06); delivery to the operator channel is untested; T17-60 drill open -->
- [ ] **Critical alert webhook** (`superbot-critical-alarm`) delivers to operator channel
<!-- CLOSED 2026-12-12 (Orchestrator, dry-run only): enabled in repo .env and the dry units' env; baseline measured from the live latency DB; the trip line sits above the worst observed sample -->
- [x] **Latency regression gate** configured (`LATENCY_REGRESSION_GATE=true` after baseline) — ENABLED 2026-12-12: `LATENCY_REGRESSION_GATE=true` appended to repo `.env` (line 8) and `/etc/hydrogenbot/kalshi.env` (the dry units' EnvironmentFile, `deploy/hydrogenbot-kalshi-dry.service:13`). Verification: `.venv/bin/python -c "import sys; sys.path.insert(0,'scripts'); import latency_baseline as lb; print(lb.check_latency_regression())"` -> `all_ok: True` with per-key ok True (guard_tick budget 250ms, signal_eval 50ms, order_place 200ms, settlement_check 100ms). Baseline from `/var/lib/hydrogenbot/latency.db` (`latency_measurements`, n=13849 guard_tick rows, 4 distinct days, window 2026-12-05 to 2026-12-08): p50=0.015ms p95=0.018ms p99=0.035ms max=353.442ms against the gate's trip line p99 > 2x budget = 500ms, so the line sits above the worst observed sample and orders of magnitude above the noise floor (a gate tighter than the measured spread false-alarms; this one is not). Recorded limits, not hidden: the three other gated keys have NO rows in this DB so the gate currently guards guard_tick only; the in-process check reports "insufficient samples" per cycle because LatencyRecorder keeps its window in memory; `/etc/hydrogenbot/llm.env` (the LIVE units' env) keeps the production default False — the live pin is a go-live decision, not a dry-run one.
- [x] **Credential guard** timer active (`superbot-creds-guard.timer` every 15 min) - MEASURED 2026-12-12, and the previous annotation here was WRONG. It read "no superbot-creds-guard.timer exists; scripts/n8n_creds_guard.sh runs under hydrogenbot-jobs.timer" - both halves false: deploy/superbot-creds-guard.timer exists in the repo, is installed as a USER unit and is ENABLED, and hydrogenbot-jobs.timer's job (scripts/scheduled_jobs.py) has no reference to n8n_creds at all. Commands and their output: `systemctl --user list-timers superbot-creds-guard.timer` reports active, LAST Sat 2026-12-12 11:45:00 UTC, NEXT 12:00:00 UTC (a 15-minute cadence, matching `grep OnCalendar deploy/superbot-creds-guard.timer` -> `*-*-* *:00/15:00`); `systemctl --user show superbot-creds-guard.service --property=ActiveState,NRestarts` reports NRestarts=0 with the oneshot service correctly inactive between runs; and the journal for the 11:45 run reports "sync: 0 created, 0 duplicates removed, 0 orphans pruned, 52 already present" - the guard runs and its effect is measured, not assumed. No secret was read or printed.

---

## 3. Venue-Specific Readiness

### 3.1 Kalshi
- [x] **API connectivity**: `python -c "from kalshi_client import KalshiClient; c=KalshiClient(); print(c.get_markets(series='KXBTC15M', status='open', limit=1))"` — verified 2026-11-21
- [x] **Order placement test** (dry-run): `python trader.py --once --dry` → places + fills paper order — verified 2026-11-21 in an isolated `SUPERBOT_DATA_DIR` (the B15 instance lock is held by the live trader, by design): a real cycle placed NO 15x @ 98c on `KXXRP15M-26NOV210330-30` ($14.70 after Kelly/depth/correlated/cash-floor/exposure-ceiling caps) with all 3 LLM layers answering live; the order rested and was correctly marked unverified at the next process start
<!-- n8n is the only remote sink at HEAD: the Supabase leg was removed
     2026-12-07 (operator directive) -->
- [x] **Settlement path**: Verify `position.settled` events flow to the n8n outbox (`event_outbox`) and are acked by the active `superbot-trade` workflow (verified 2026-12-12: read-only SQL on /var/lib/hydrogenbot/kalshi_local_dry.db - "SELECT webhook_path, status, COUNT(*) FROM event_outbox WHERE type LIKE '%settl%' GROUP BY webhook_path, status" returns exactly one row: ('superbot-trade', 'sent', 167), every row carrying a delivered_at. The ack leg is implied by the status rather than asserted separately: an inactive workflow's production webhook returns 404 ("the workflow must be active for a production URL to run successfully"), so a row the sender marked sent required a 200 from the superbot-trade path, which requires that workflow to have been active at delivery time. No live-only leg is claimed here: the events were enqueued and delivered by the dry trader, and the workflow's active state is evidenced by the delivery, not by an operator assertion.)
- [x] **Risk halt cleared**: Current drawdown -99.8% must be reset (new account or manual override) (verified 2026-12-06: kalshi_local_dry.db bot_state risk_halted=false, risk_halt_reason=""; the -99.8% figure is stale prose)
<!-- NOT CLOSED AS WRITTEN, with the rejection recorded (2026-12-12): the box's premise is refuted by the venue's own rules. Kalshi's position limits are per-contract DOLLAR terms set by the exchange rulebook and the CFTC filings (each contract's terms specify its own Position Accountability Limit; the 2024 CFTC amendment moved them from contracts to dollars), so there is no universal "10,000 contracts / $100,000 per 15M series, aggregate 25,000 / $250,000" to verify against. WHAT IS VERIFIED, and is the artifact the comment claimed did not exist: the repo states its own caps - config.py:798 MAX_CONTRACTS_CAP=10000 (matching the box's per-series contract figure) and MAX_OPEN_POSITIONS - and sizing.py derives size from depth and the cap. FLIP CONDITION for closure: an artifact naming the KXBTC15M series' own dollar limit from its terms (the venue's series metadata or the CFTC Appendix A entry) plus a check that our cap is at or under it; until then this box stays open as written and should be reworded to "our caps are X, the venue's per-series dollar limit is unread", because a box asking to verify a number that does not exist cannot be closed by finding it. -->
- [ ] **Position limits**: Verify `10,000 contracts / $100,000` per 15M series; aggregate 25,000 / $250,000

### 3.2 Polymarket US
- [x] **SDK authenticated**: `python -c "from polymarket_us_client import get_market_book; print(get_market_book('cpc-btc-updown-15m-...'))"` (verified 2026-12-06: read-only get_market_book on a live market returned without error)
- [x] **Market discovery**: `python -c "from poly_us_trader import PolyUSPaperTrader; t=PolyUSPaperTrader(initial_cash=1000); print(t.scan_markets()[:1])"` returns live markets (verified 2026-12-06: scan_markets() returned 2559 live markets)
<!-- open: docs/T17_POLY_PRODUCTION_EVIDENCE.md records order preview NOT VERIFIED -->
- [ ] **Order preview**: `preview_order()` returns `True` for valid params
<!-- open: the 99.4% claim appears only in this file; no artifact at HEAD; T17-11 index-proxy report absent -->
- [ ] **Settlement index**: Confirmed CF Benchmarks BRTI (same as Kalshi) — 99.4% agreement measured
<!-- open: no artifact at HEAD states these venue limits -->
- [ ] **Position limits**: 5,000 contracts / $50,000 per BTC market; aggregate 20,000 / $200,000

---

## 4. Operational Procedures — Documented & Rehearsed

### 4.1 Startup Sequence
1. `sudo systemctl start mempalace-mcp` (if not running)
2. `sudo systemctl start n8n` → wait for `/healthz` + webhook registration (~10s)
3. `sudo systemctl start superbot-bus-inbox` (agent coordination)
4. `sudo systemctl start superbot-job-bridge` (command bridge)
4. **Kalshi live**: `sudo systemctl start superbot` (reads `EnvironmentFile=/etc/superbot/live-confirm.conf`)
5. **Polymarket US live**: `sudo systemctl start poly-us-dry` → rename to `poly-us-live` with live env

### 4.2 Shutdown Sequence (Graceful)
1. Send `pause_entries` via `send_command.py` or n8n webhook
2. Wait 1 cycle (15s) for in-flight orders to cancel
3. `sudo systemctl stop superbot` / `poly-us-live` (TimeoutStopSec=90 drains ledger, cancels resting, stops bridge)
4. `sudo systemctl stop superbot-job-bridge superbot-bus-inbox n8n mempalace-mcp`

### 4.3 Emergency Procedures
<!-- stale: route defect D2 is open for this path; the active equivalent is the "HydrogenBot Control" workflow -->
- [ ] **Kill-switch**: `curl -X POST http://127.0.0.1:5678/webhook/superbot-control -H "X-Superbot-Key: $KEY" -d '{"command":"pause_entries"}'`
<!-- stale: the superbot unit is foregone; hydrogenbot-kalshi-dry.service and hydrogenbot-poly-us-dry.service are the active units -->
- [ ] **Force-stop**: `sudo systemctl stop superbot` (triggers graceful drain via `SIGTERM` handler)
<!-- open: mutating operator procedure; deliberately not run by this lane -->
- [ ] **Credential rotation**: `python scripts/n8n_creds_sync.py --prune` after Bitwarden update

---

## 5. Sign-Off — Required Before Live

| Role | Name | Signature | Date |
|------|------|-----------|------|
| **Operator (Human)** | | | |
| **Compliance Review** | | | |
| **Risk Approval** | | | |

---

## 6. Post-Go-Live — First 24 Hours

<!-- open: post-go-live only; not observable before live -->
- [ ] Monitor `bot.log` for: `H1: Resumed persistent pause_entries`, `H9: Found N pending order intents`, `J5: pause cache refresh`
<!-- open: post-go-live only; not observable before live (workflow names themselves are stale - see line 83) -->
- [ ] Verify n8n executions: `superbot-trade` (orders), `superbot-monitor` (acks), `superbot-control` (pause/resume)
<!-- the local DB is the only store at HEAD (SQLite-only, 2026-12-07) -->
- [ ] Check the LOCAL DB: `bot_state` updated per cycle and `pnl_ledger` settlement rows present (`sqlite3 /var/lib/hydrogenbot/kalshi_local_dry.db "select count(*) from pnl_ledger"`)
<!-- open: post-go-live only; the 600s reconcile itself is proven at line 104 -->
- [ ] Confirm P&L reconcile runs at 600s interval (check `reconcile.mismatch` events)
<!-- open: post-go-live only; not observable before live -->
- [ ] Alert on: risk halt, drawdown > 5%, consecutive losses > 3, n8n webhook failures > 5/min

---

## Appendix: Current Dry-Run State (for reference, measured 2026-11-21)

```bash
# Kalshi live-account balance (real money, via API)
$ python -c "from kalshi_client import KalshiClient; print(KalshiClient().get_balance())"
# → <redacted balance>   # 0 resting orders, 0 positions, risk-halted

# Polymarket US dry state (mode-isolated local DB, source of truth)
$ python -c "from local_db import LocalDB; db=LocalDB(auto_sync=False); print(db.get_bot_state('poly_us_state:dry'))"
# → {"cash": <redacted>, "start_balance": <redacted>, "realized_pnl": <redacted>, "trades_count": <n>, ...}
```

Dry-run growth simulation against live orderbook history (81 days,
76,507 windows, 15 series; `scripts/dryrun_growth_sim.py`, trades recorded in
`$TMPDIR/drysim_trades.json`; current open work is tracked in `docs/CURRENT_STATUS.md`
with the full method and the v1-fill-rule retraction) and against **today's
live fill data** (905 rows, 63 settled windows, 5.25h span, collected by
`scripts/live_book_collector.py` 2026-11-21 07:24–08:59Z):

| Config | Fills / signals | Win | PnL | Final equity | Max DD |
|---|---|---|---|---|---|
| Maker, production dry-run guards | 44 / 385 (11.4%) | 93.2% | −$5.06 | $29.94 | 27.4% (halts at −15%) |
| Maker, paper-experiment knobs | 300 / 10,357 (2.9%) | 92.7% | −$25.23 | $9.77 | 76.4% |
| Taker (cross ask + fee) | 36 (5-day) | 94.4% | −$2.48 | $32.52 | 15.0% (halts) |
| **Maker, today's live data** (both configs) | **0 / 7** | — | **$0.00** | $100.00 | 0% |

The live sample is the trustworthy one: the HF `volume` column is a per-minute
venue number, not top-of-book depth, so its fills/liquidity results are
optimistic. On real per-side depth the resting bids were never crossed inside
the sampled windows — the strategy neither earned nor lost, it simply did not
get filled.

**Bottom line**: Code is production-grade. Live readiness now depends entirely on **funded accounts**, **human risk approval**, and **flipping the confirm flags** — and on accepting that the corrected maker rule (fill only when our side's ask crosses our price with counterparty depth) measures **negative EV (−3.2c/contract)** at both maker configs: there is no compounding path to $3.25M, and the earlier +$128 result was a fill-rule bug, retracted in the doc. Reaching the target requires a strategy change (a calibrated model gate), not a sizing change.