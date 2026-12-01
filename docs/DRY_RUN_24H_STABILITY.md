# 24-hour isolated dry-run stability

## Run identity

- Lane: `lane/alpha`
- Launch HEAD: `fe12df1`
- Started: 2026-12-01 16:46 UTC
- Supervisor PID: 218222 (`timeout 86400`)
- Mode: dry run only; no live-order flag and no risk-cap changes
- Primary log: `/tmp/opencode/soak/trader.log`
- Rotating application log: `/tmp/opencode/HydrogenBot/bot_dry.log`
- Data, paper state, SQLite DB, and instance lock: `/tmp/opencode/soak/data`
- Instance lock: `/tmp/opencode/soak/data/.lock_kalshi`

## Exact launch command

```bash
cd /tmp/opencode/HydrogenBot
SUPERBOT_DATA_DIR=/tmp/opencode/soak/data \
SUPERBOT_LOCAL_DB_DIR=/tmp/opencode/soak/data \
DRY_RUN=true \
timeout 86400 .venv/bin/python trader.py --dry --interval 15 \
  > /tmp/opencode/soak/trader.log 2>&1
```

## First-hour checkpoint

Checkpoint evidence was captured at 2026-12-01 17:47:12 UTC:

- Supervisor PID 218222 and trader child PID 218225 were alive; crashes: 0.
- Completed cycles: 931, from the delivered monitor heartbeat.
- Orders: 0; fills: 0, from the isolated SQLite DB.
- n8n HTTP 403 occurrences: 0.
- SQLite `database is locked` occurrences: 0.
- Heartbeat stalls: 0 observed. Five monitor heartbeats were delivered, with
  a maximum gap of 15 minutes 5 seconds.
- No traceback, unhandled cycle error, or slow-cycle warning occurred.
- Recurring warnings: 153 zero-tradeable-market alerts and 22 insufficient
  bid-history stability warnings, plus the two startup warnings for fail-open
  LLM veto and the occupied agent-bus address.

The process continued cycling after the checkpoint and retained the isolated
lock. Zero orders/fills reflects zero tradeable markets; this first-hour result
is process-stability evidence only, not strategy-edge or live-readiness proof.
The original 24-hour soak remains running.

Detailed evidence: `/tmp/opencode/HydrogenBot-task-reports/gamma-soak-hour1.md`.
