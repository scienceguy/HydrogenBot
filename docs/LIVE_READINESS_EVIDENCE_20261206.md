# Live-readiness evidence re-baseline - 2026-12-06 (Delta lane, HEAD c00c5cb)

Scope: every unchecked `- [ ]` box in `docs/LIVE_READINESS_CHECKLIST.md`
(last baselined 2026-11-21). Each verdict is either PROVEN (command + result
recorded in the box) or KNOWN-STALE/UNPROVEN (annotated beside the box, left
unchecked). The count is re-derivable with
`tools/condition2_census.py` (funnel: 208 lines -> 48 rows matched -> N open).

## Funnel

| Stage | Count |
|---|---|
| Unchecked boxes in (file at c00c5cb) | 48 |
| Proven closed 2026-12-06 (ticked) | 15 |
| Proven still open (evidence missing) | 20 |
| Known-stale (annotated, unchecked) | 13 |

48 = 15 + 20 + 13.

## Boxes proven closed (evidence recorded in the box itself)

| Line | Box | Evidence (2026-12-06) |
|---|---|---|
| 42 | KALSHI_KEY_ID + pem match live account | read-only authenticated GET with KALSHI_KEY_FILE=/home/ubuntu/.secrets/kalshi_private.pem + unit KALSHI_KEY_ID: request succeeded; balance value not printed (redaction rule) |
| 43 | Verify via get_balance() | same read-only call; keys resolve to the live account; balance redacted |
| 46 | Polymarket US health_check | `polymarket_us_client.health_check()` -> True |
| 53 | KALSHI_BASE_URL | config.py:122 default equals the required URL (env unset) |
| 81 | n8n running on 5678 | `systemctl is-active n8n` -> active; `curl /healthz` -> 200 |
| 82 | n8n_health_check -> True | `n8n_client.n8n_health_check()` -> True (monitor webhook, ack-only, no side effects) |
| 85 | Shared palace dir/perms | `stat /var/lib/superbot/mempalace` -> 2775 root:superbot |
| 87 | Local DB at $SUPERBOT_LOCAL_DB_PATH | unit env pins /var/lib/hydrogenbot/kalshi_local_dry.db; file present, 21 tables |
| 88 | maybe_prune() hourly | local_db.py:2189 calls maybe_prune(); defined at 2255 ("Hourly retention prune"); the "18 tables" clause is stale (21 measured) |
| 89 | control_inbox/bus_inbox/control_state | sqlite_master lists all three in kalshi_local_dry.db (and control.db) |
| 104 | PnL reconcile runs at 600s | trader.py:104 wires pnl_reconcile.maybe_reconcile_session_pnl; config.py:535 PNL_RECONCILE_INTERVAL_S=600.0 |
| 106 | Drift > $0.01 -> repair + alert | config.py:536 PNL_DRIFT_TOLERANCE=0.01; pnl_reconcile.py:89-95 repairs and emits reconcile.mismatch (trader.py:3297) |
| 121 | Risk halt cleared | kalshi_local_dry.db bot_state: risk_halted=false, risk_halt_reason="" |
| 125 | Polymarket SDK authenticated | read-only `get_market_book(<live market>)` returned without error |
| 126 | Polymarket market discovery | `PolyUSPaperTrader.scan_markets()` returned 2559 live markets |

## Known-stale (left unchecked, annotated)

| Line | Box | Why stale (measured 2026-12-06) |
|---|---|---|
| 54 | SUPABASE_URL/SERVICE_KEY | supabase_client.py absent at HEAD; SQLite is the only database (CURRENT_STATUS.md rules) |
| 83 | Workflows active (lowercase names) | lowercase names absent; equivalents active: HydrogenBot Control/Monitor/Trade/Backtest/Data Collect/Coordinate (n8n list, 31 active total); D2 route defects still open |
| 84 | mempalace-mcp.service | system unit inactive; bridge runs as user unit mempalace-hub.service (active); T17-62 open |
| 86 | bridge status() | status() at HEAD publishes an event (mempalace_bridge.py:219), not a health read |
| 90 | Supabase accessible | same as line 54 |
| 91 | supabase health_check | supabase_client.py absent at HEAD |
| 105 | Compare local vs Supabase vs n8n | pnl_reconcile is local-only at HEAD (local_reference_pnl) |
| 110 | LATENCY_REGRESSION_GATE=true | default False (config.py:556); baseline doc docs/LATENCY_BASELINE.md exists but gate not enabled |
| 111 | superbot-creds-guard.timer | no such unit; scripts/n8n_creds_guard.sh runs under hydrogenbot-jobs.timer (active) |
| 120 | Settlement to n8n -> Supabase | Supabase leg absent; n8n leg active as "SuperBot Settlement PnL" |
| 150 | Kill-switch curl /webhook/superbot-control | route defect D2 open; active equivalent workflow "HydrogenBot Control" |
| 151 | Force-stop superbot | unit foregone; hydrogenbot-kalshi-dry.service and hydrogenbot-poly-us-dry.service active |
| 170 | Check Supabase post-go-live | Supabase is absent at HEAD (see line 54) |

## Proven still open (evidence missing)

| Line | Box | Missing evidence |
|---|---|---|
| 41 | Kalshi funded >= $1,000 | accounting state; no authorized funding proof; balance not printable here |
| 44 | Polymarket US live funded | live account unfunded by design (dry-only lane) |
| 45 | Poly creds in Bitwarden | Bitwarden session not used; presence unverified |
| 50 | KALSHI_CONFIRM_LIVE=true | measured false (correct for dry; live gate deliberately unopened) |
| 51 | POLY_CONFIRM_LIVE=true | absent in .env; unit env sets false |
| 52 | DRY_RUN=false | measured DRY_RUN=true in repo .env |
| 55 | N8N_API_KEY set | not in repo .env nor hydrogenbot-job-bridge unit env |
| 56 | SUPERBOT_WEBHOOK_SECRET matches n8n | *_FILE refs pinned by unit env; secret-vs-n8n match unverified |
| 57 | SUPERBOT_ALERT_WEBHOOK_URL set | not found in .env or unit envs |
| 103 | Fills recovered from venue | observable only with a real live venue position (by design) |
| 109 | Critical alert webhook delivers | "SuperBot Critical Alert" active (n8n list); delivery to operator channel untested; T17-60 drill open |
| 122 | Kalshi position limits | no artifact at HEAD states the venue limits |
| 127 | Poly order preview | docs/T17_POLY_PRODUCTION_EVIDENCE.md records order preview NOT VERIFIED |
| 128 | BRTI 99.4% agreement | claim appears only in this checklist; no artifact; T17-11 open |
| 129 | Poly position limits | no artifact at HEAD states the venue limits |
| 152 | Credential rotation --prune | mutating operator procedure; not run by this lane |
| 168 | Monitor bot.log post-go-live | post-go-live only; not observable before live |
| 169 | Verify n8n executions post-go-live | post-go-live only |
| 171 | Confirm P&L reconcile at 600s post-go-live | post-go-live only (the reconcile itself is proven, line 104) |
| 172 | Alert thresholds post-go-live | post-go-live only |

## Cross-check against docs/CURRENT_STATUS.md (dedup deferred)

Same item, two homes (report only, no edits made):

- Checklist line 54/90/91/105/120 (Supabase) ~ CURRENT_STATUS "SQLite is the
  only database" rule and T17-61 (Supabase purge).
- Checklist line 110 (latency gate) ~ T17-64 (p95/p99 latency evidence).
- Checklist line 109 (critical alert webhook) ~ T17-60 (kill-switch drill).
- Checklist line 83 (workflows active) ~ AGENTS.md n8n defects D1/D2.
- Checklist line 84/86 (MemPalace bridge) ~ T17-62 (managed mempalace-mcp).
- Checklist line 128 (BRTI agreement) ~ T17-11 (index-proxy error report).
- Checklist line 121 (risk halt) ~ CURRENT_STATUS verification caveats.
- Checklist lines 122/129 (venue position limits) ~ T17-01/T17-12 (production
  catalog and rules evidence).

## Reproduction

All commands above are read-only: git log/grep, stat, systemctl is-active,
curl health probe, sqlite `file:...?mode=ro` queries, signed/authenticated
venue GETs, the n8n list, and three in-repo python reads. No live order, no
risk-cap or sizing change, no secret printed, no unit touched.