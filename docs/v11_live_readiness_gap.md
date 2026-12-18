# Live-Readiness Gap Analysis -- v11 Dry-Run Goal Audit

**Prepared by:** Greek hand delta (hand 4 of 24) / OpenCode Subagent  
**Date:** December 18, 2026  
**Target Repository:** `/tmp/opencode/HydrogenBot`  
**Reference Sources:** `docs/LIVE_READINESS_CHECKLIST.md`, `task-reports/TASK_LEDGER.MD`, `task-reports/NEXT_SIGNALS.md` (read-only)

---

## 1. Executive Summary

This report audits the live-readiness checklist (`docs/LIVE_READINESS_CHECKLIST.md`) against the current v11 dry-run goal state and recorded repository artifacts. Infrastructure, credential, config-hash, and dry-run gate boxes have recorded evidence. The v11 strategy work is **not** complete: helper modules have landed, but maker-markout measurement, order-type historical attribution, Poly US broader venue parity, v11 equity/drawdown integration, and walk-forward acceptance metrics remain open. Actual deployment remains **CONDITIONAL** pending real capital funding, explicit confirmation flags (`CONFIRM_LIVE=true`, `POLY_CONFIRM_LIVE=true`, `DRY_RUN=false`), and operator sign-off.

---

## 2. Item-by-Item Checklist Audit

| Item ID / Description | Status | Recorded Command / Test / Commit / Evidence |
|---|---|---|
| **Kalshi: Account Funded >=$1,000** | **BLOCKED-OPERATOR** | Real balance is $9.82 (2026-12-13, authenticated GET via `KalshiClient`). Requires explicit operator funding action. |
| **Polymarket US: Account Funded >=$500** | **BLOCKED-OPERATOR** | Balance is ~$34 cash / ~$35 equity (2026-12-12, `health_check()` verified). Requires operator funding action. |
| **Credential Sync (n8n 49/49)** | **TICKED** | `python scripts/n8n_creds_sync.py --check` verified 49/49 present (2026-11-21). |
| **KALSHI_CONFIRM_LIVE=true** | **BLOCKED-OPERATOR** | Set to `true` only when intending to trade real money (operator action). |
| **POLY_CONFIRM_LIVE=true** | **BLOCKED-OPERATOR** | Set to `true` only when intending to trade real money (operator action). |
| **DRY_RUN=false** | **BLOCKED-OPERATOR** | Default `true` for safety; set to `false` only by operator for live trading. |
| **KALSHI_BASE_URL** | **TICKED** | `https://external-api.kalshi.com/trade-api/v2` (verified 2026-12-06). |
| **SUPERBOT_LOCAL_DB_PATH** | **TICKED** | Present with 21 tables, 77 pnl_ledger rows (verified 2026-12-07). |
| **Credential References (`*_FILE`)** | **TICKED** | 10 names resolved / checked (commit `7ba43e3`, ledger L230). |
| **Config Hash Repro / Pins (G10)** | **TICKED** | `ops_env_hash_repro.py --check` verified matching pins in `/etc/systemd/system/*.service.d/zz-config-hash.conf` (commit `7ba43e3`, ledger L230). |
| **Risk Parameters (`PER_TRADE_PCT`, etc.)** | **TICKED** | Configured in `config.py` (e.g., `PER_TRADE_PCT=0.0018`), verified via unit tests and self-review. |
| **Infrastructure & n8n** | **TICKED** | Active on loopback, 31 active workflows, `/healthz` returning 200 (verified 2026-12-06). |
| **MemPalace Bridge & Hub** | **TICKED** | `mempalace-hub.service` active, `curl http://127.0.0.1:8765/healthz` returns `ok` (verified 2026-12-10). |
| **Kill-Switch (pause/resume)** | **TICKED** | Tested via `send_command.py` webhooks; two-key resume enforced (verified 2026-11-21). |
| **PnL Reconciliation** | **TICKED** | `pnl_reconcile.local_reference_pnl` running locally every 600s (`config.py:535`, verified 2026-12-07). |
| **Latency Regression Gate** | **TICKED** | `LATENCY_REGRESSION_GATE=true` enabled in `.env` and `/etc/hydrogenbot/kalshi.env`; `check_latency_regression()` returns `all_ok: True` (2026-12-12). |
| **Sub-Second Tick-to-Submit** | **OPEN** | **Blocked on architecture:** Cycle-scan structure takes ~15s per loop. Requires WS-driven entry (AGENTS.md section 6). Next step: wire WebSocket event evaluation and submit action. |
| **Credential Guard Timer** | **TICKED** | `superbot-creds-guard.timer` active (NRestarts=0, verified 2026-12-12). |
| **Kalshi API & Dry Run Execution** | **TICKED** | `python trader.py --once --dry` places and fills paper orders successfully in isolated DB (verified 2026-11-21). |
| **FX/Commodity Spot Leg (Pyth)** | **BLOCKED-OPERATOR** | KXEURUSD15M and 13 siblings require Pyth API key (`~/.secrets/bw/pyth_*_api_key.json`). Blocked on operator key provision. |
| **Polymarket US SDK & Discovery** | **TICKED** | `scan_markets()` returns live markets; `get_market_book()` verified (verified 2026-12-06). |

---

## 3. Newly Relevant v11 Evidence Gates

Per the current repository ledger (`task-reports/TASK_LEDGER.MD`) and continuity headers, the following v11 evidence gates are established. Unless satisfied by committed artifacts, each is marked **OPEN**:

1. **1s / 3s / 10s Maker Markout Measurement:**  
   - **Status:** **OPEN**  
   - **Evidence / Citation:** `docs/v11_loss_attribution.md` records terminal settlement markouts but explicitly reports 1s/3s/10s post-fill mid markouts as `UNMEASURED` because BBO/orderbook snapshots are absent for the recorded window. Next step: record BBO snapshots around the next paper fills and compute the three markouts.
2. **Order-Type Recording:**  
   - **Status:** **OPEN**  
   - **Evidence / Citation:** `docs/v11_loss_attribution.md` shows all 141 historical order rows are `unrecorded_in_order_table`; only the separately recovered fill rows carry a taker/maker field. This historical gap must not be described as fully recorded.
3. **Poly US Ticker / Venue Parity:**  
   - **Status:** **OPEN**  
   - **Evidence / Citation:** `docs/v11_loss_attribution.md` now parses the recorded Poly US slug and separates the recovered fill from the 141-row Kalshi baseline. Broader cross-venue price/settlement parity is not demonstrated by this artifact.
4. **Equity / Drawdown Accounting:**  
   - **Status:** **OPEN**  
   - **Evidence / Citation:** Existing risk accounting has tests, but the v11 `v11_risk.py` helper is not yet wired into the dry-run decision path, so v11 equity/drawdown behavior is not yet measured in production-like paper cycles.
5. **Walk-Forward Acceptance Metrics:**  
   - **Status:** **OPEN**  
   - **Evidence / Citation:** `tools/v11_sweep_metrics.py` now exists and defines exact acceptance boundaries, but there is **no committed v10-vs-v11 walk-forward result** and no ≥50-trade OOS pass. Prior replay evidence does not establish the v11 acceptance criteria.

---

## 4. Contradictions Between Checklist Wording and Current Evidence

- **Capital Balances:** The checklist summary previously suggested balances were nominal or pending, whereas authenticated API reads confirm real balances exist ($9.82 on Kalshi, ~$34 cash / ~$35 equity on Polymarket US), which remain below recommended production thresholds ($1,000 / $500).
- **Config Hash Pins:** Historical draft pins in documentation templates diverged from running unit actuals until re-pinned and installed via drop-in configurations (`7ba43e3`), reconciling git configuration state with runtime processes (`ops_env_hash_repro.py`).

---

## 5. Summary of Actions and Risks

- **Files Touched:** Created `docs/v11_live_readiness_gap.md`. Read-only audit of `docs/LIVE_READINESS_CHECKLIST.md`, `task-reports/TASK_LEDGER.MD`, and `task-reports/NEXT_SIGNALS.md`.
- **Skipped / Unchecked:** Did not modify any Python source code, databases, environment files, or live system units, in strict adherence to read-only constraints.
- **Risks for Operator:** Live trading must not be enabled until the operator funds accounts to recommended levels, provisions the Pyth API key (if trading FX/commodity series), and explicitly toggles `CONFIRM_LIVE` / `DRY_RUN` flags. Ponytail ultra mode verified; no over-engineering introduced.
