# Current status and open work

Date: 2026-11-28. This file replaces the historical task registers and carries
forward their unresolved work, not their stale claims. Statuses below were
migrated from the v17 register and the verified audit backlog at `a5d8def`.
Reverify each item on the integration HEAD before acting or reporting it done.

## Non-negotiable operating rules

- Dry-run only by default. Live orders, larger size, and looser risk limits
  require recorded human approval.
- NO-only, hold to settlement. Only unfilled entry orders may be cancelled.
  NO-only edge is UNMEASURED until T17-08; maker entry remains disabled until
  real fills prove a positive lower bound.
- Use real production data only. Missing data means no fill. Never invent
  prices, probabilities, balances, fees, queue position, slippage, or fills.
- Dry and live must share strategy, gates, sizing, caps, fees, and feeds. Only
  adapters, keys, state namespaces, and log paths may differ.
- SQLite is the only database (no Supabase since the operator directive of
  2026-12-07). The n8n outbox is the only remote sink: its rows stay local
  until they are acked, and it never carries database authority.
  n8n, MemPalace, REST, DB, and LLM work stay off the tick-to-order path.
- Use exactly one MemPalace and independent review for money-path changes.
- Cross-venue pairs are basis deviation, not arbitrage.
- Forecasts are outputs, never strategy evidence or a reason to tune size,
  bands, gates, or limits. Historical growth forecasts are not carried forward.

Gate order: T17-00 through T17-04, then T17-50, T17-06, T17-07, and T17-08.
Stop and report if no NO region has a positive market-clustered net-of-fee
lower bound. Do not widen bands or relax thresholds to create edge.

## Verification and promotion caveats

- `docs/BASELINE_STATUS.md` is the current measured-red baseline: 30 failed,
  1648 passed, 10 skipped, with `verify_undefined` failing on `trader.py`.
  This is not a validated, publication-ready, or live-ready baseline.
- Live promotion requires held-out real-data NO-only net EV with a clustered
  lower bound above zero over at least 300 settled markets and 14 UTC days,
  then explicit human approval. Apply the pre-registered risk limits in
  `docs/EVAL_PROTOCOL.md`; a negative result is a valid deliverable.
- `docs/T17_POLY_PRODUCTION_EVIDENCE.md` is the newest production-market
  evidence. Current rules and account-applicable fee-tier proof remain open.
  A 401/429 is not evidence of absence; a missing active-catalog row proves
  only absence from that snapshot.
- Repository visibility is intentionally public by operator decision. Gitleaks
  found no credentials, but the tracked template project-ID-shaped literal
  and two ignored paper balance fields still need explicit disposition.
  Never print secrets, raw balances, account IDs, or connection strings.
- Historical handoff balances and replay PnL are not production evidence.
  Read venue/state evidence directly; never repeat prose balances as current.

## Migrated v17 register

| ID | Migrated state | Remaining acceptance gap |
|---|---|---|
| F-01..F-30 | PARTIAL | F-04/F-05 reviewed; F-12 authority audit failed; F-23 purge open; remaining findings need HEAD verification. |
| C-a..C-m | PARTIAL | C-a floor removed; C-b sigma V2 default false; other corrections remain unverified. |
| T17-00 | PARTIAL | Register migrated; findings still require systematic HEAD verification. |
| T17-01 | PARTIAL | Production catalog evidence exists; current rules and account fee tier are unverified. |
| T17-02 | PARTIAL | Hygiene report exists; template literal and ignored balance fields need disposition. |
| T17-03 | PARTIAL | Gate fixes reviewed; current integrated HEAD verification remains. |
| T17-04 | PARTIAL | Duplicate band/window/sizing definitions still need one accepted authority. |
| T17-05 | PARTIAL | Foundation refresh is separately owned; this cleanup removes historical artifacts. |
| T17-06 | PARTIAL | Complete dry/live parity and config-hash live-refusal evidence. |
| T17-07 | PARTIAL | Finish real-data provenance and remove any remaining synthetic fallbacks. |
| T17-08 | OPEN | Run the pre-registered NO-only calibrated-gate study and record its conclusion. |
| T17-50 | PARTIAL | Protocol exists; complete NO-only/risk/stop-rule alignment and dataset manifest. |
| T17-51..53 | OPEN | Build honest real-log forecasts, independent model families, calibration and coverage tracking. |
| T17-61 | PARTIAL | Resolve JSON/DB dual authority, migration/fail-open paths, and backup/network-down drills. (The Supabase purge is DONE: the DB is local SQLite only and the docs no longer name Supabase; the remaining work is the drills.) |
| T17-62 | PARTIAL | Finish managed mempalace-mcp service, direct-open retirement, restart and recovery evidence. |
| T17-63 | OPEN | Complete task leases and enforced different-agent review. |
| T17-10 | PARTIAL | Native feed path remains opt-in; Cryptofeed production smoke failed and is not evidence. |
| T17-11 | PARTIAL | BRTI tracker exists; per-asset index-proxy error report/histogram is absent. |
| T17-12 | PARTIAL | Verify complete Kalshi/Polymarket US WS depth and book-age integration. |
| T17-13 | PARTIAL | Durable archive, collector service and integrity evidence are incomplete. |
| T17-16 | PARTIAL | Merge-enforced held-out lower-bound promotion is not verified. |
| T17-20..25 | OPEN | After-gate model work and promotion are not established. |
| T17-30..32 | OPEN | After-gate basis-deviation study only; no execution or arbitrage claim. |
| T17-40..43 | OPEN | Lower-bound Kelly, correlated budget, reconciliation, drills and ramp acceptance remain. |
| T17-60 | PARTIAL | Complete event catalog, kill-switch drill and fresh-VPS import/outage replay evidence. |
| T17-64 | PARTIAL | Event-driven entry and accepted p95/p99 production latency evidence remain. |
| T17-70..71 | PARTIAL | Reproducible fresh-VPS, offsite restore and compliance evidence remain. |

Ponytail audit finding 20 remains covered by T17-16 and T17-20..25: an ML
fair-value model can filter signals without live accuracy validation. Keep ML
paper-only until outcome logging, rolling calibration metrics, and held-out
promotion evidence exist; do not infer that loading a model proves its value.

## Verified audit backlog still open

These are lower-priority than the MUST gate, but they are not closed:

- P1: unify Polymarket cancellation resolution. P2: remove unused client
  wrapper/slippage code. P3: deduplicate halt payload construction. P4: correct
  maker-entry text. P5: schedule or fold the Poly ledger audit into digest.
- I1: retire unused continuity/persona code after reference proof. I2: reconcile
  package/test dependency declarations. I3/I7: remove or isolate unscheduled
  research code and dependencies. I4: bound deploy release retention. I5:
  deduplicate event validation. I6: revisit telemetry coalescing only on duplicate
  pages. I8: make CI skips visible. I9: smoke-test retained backtest CLIs and
  delete obsolete log-dump probes.
- K1: verify the unified market-daily-loss base against live config. K2 fresh
  stability delay and K3 disabled hedges are documented design decisions, not
  silent bugs.
- V1: rollback must restore the previous unit text as well as the release link.

## Current guides and evidence retained

Keep `AGENTS.md`, `README.md`, `ORCHESTRATOR_GUIDE.md`, `SECURITY_NOTES.md`,
`COMPLIANCE_BRIEF.md`, `docs/OPERATOR_CHECKLIST.md`, `docs/EVAL_PROTOCOL.md`,
`docs/LIVE_READINESS_CHECKLIST.md`, `docs/vps-runbook.md`, `docs/BASELINE_STATUS.md`,
`docs/T17_*`, and the current T16 gate/local-DB/palace/band evidence. Historical
registers, handoffs, review packets, forecasts, and completed reconciliations
are not alternative authorities.
