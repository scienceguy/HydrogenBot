# HydrogenBot dry-run SuperBot

Dry-run only — Kalshi + Polymarket.US paper trading. No live orders, no real balances.

## Current Architecture (dry-only)

| File | Purpose |
|------|---------|
| `trader.py` | Main trading loop (Kalshi + Polymarket US, DRY_RUN=true) |
| `poly_us_trader.py` | Polymarket US paper trader (DRY_RUN=true, --dry flag) |
| `signals.py` | Signal engine (two-sided favourite maker, NO-only gates) |
| `gates.py` | Pre-entry gates (ATR hurdle, fee-adjusted EV, time-decay cushion, KL floor) |
| `kalshi_client.py` | Signed Kalshi REST client (RSA-PSS, auth verified via MCP key) |
| `fees.py` | Kalshi fee math (configurable `KALSHI_FEE_RATE`) |
| `risk.py` | Risk management (cash floor, exposure ceiling, drawdown halt, per-market loss limit) |
| `resilience.py` | Cycle supervisor with backoff and client rebuild |
| `n8n_client.py` | n8n webhook/API client (health check + HMAC-signed webhooks) |
| `local_db.py` | Local SQLite (WAL) — positions, orders, fills, ledger, control, outbox |
| `mempalace_bridge.py` | Single-owner MemPalace bridge (no-drop spill + sanctioned reads) |
| `llm_eval.py` | LLM trade evaluation (4-layer fallback, per-market verdict cache) |
| `config.py` | Central config (DRY_RUN, KALSHI_MODE, POLY_MODE, all gates) |
| `market_finder.py` | Market discovery (parallel series fetch, DuckDuckGo + Firecrawl) |
| `poly_us_stream.py` | Private order/position stream for Polymarket US |
| `crossvenue.py` | Three-way ladder comparison (spot vs Kalshi vs Polymarket) |
| `crossvenue_edge.py` | Spot-with-age getter + BRTI basis measurement |
| `fair_value.py` | Fair-value/half-life estimator over the tick cache |
| `kl_tools.py` | KL-divergence tools (symmetric KL between venue mids) |
| `decision.py` | Decision record + T15/T17 gates wiring |
| `sizing.py` | Position sizing (per-trade pct, Kelly caps, dry-only caps) |
| `box_arbitrage.py` | Cross-venue box arb engine (YES/NO legs, dry-run) |
| `pnl_reconcile.py` | P&L reconciliation (local DB only, no Supabase) |
| `backtest.py` / `backtest_engine.py` | Parameter sweep backtester (replay from stored ticks) |
| `data_collector.py` | Market data collector for backtest DB |
| `local_db.py` | Local SQLite (WAL) — positions, orders, fills, ledger, control, outbox |

## Environment (.env.example)

```env
DRY_RUN=true
KALSHI_MODE=momentum_maker
KALSHI_CONFIRM_LIVE=false
POLY_CONFIRM_LIVE=false
SUPERBOT_DATA_DIR=/var/lib/hydrogenbot
SUPERBOT_LOCAL_DB_DIR=/var/lib/hydrogenbot
SUPERBOT_LOCAL_DB_PATH=/var/lib/hydrogenbot/kalshi_local_dry.db
SUPERBOT_SHARED_EXPOSURE_DB_PATH=/var/lib/hydrogenbot/shared_exposure.db
DRY_LOG_FILE=/var/log/hydrogenbot/kalshi-dry.log
MARKOUT_LOG_FILE=/var/lib/hydrogenbot/logs/kalshi-markout.jsonl
GATES_LOG_FILE=/var/lib/hydrogenbot/logs/kalshi-gates.jsonl
PAPER_STATE_FILE=/var/lib/hydrogenbot/kalshi-paper-state.json
PAPER_POSITIONS_FILE=/var/lib/hydrogenbot/kalshi-paper-positions.json
LLM_CALIBRATION_FILE=/var/lib/hydrogenbot/logs/kalshi-llm-calibration.jsonl
TMPDIR=/var/lib/hydrogenbot/tmp
BOT_STATE_HOST=hydrogenbot
```

## Secrets (never commit)

- `~/.secrets/kalshi_private.pem` — Kalshi RSA private key (chmod 600)
- `~/.secrets/n8n_api_key` — n8n MCP integration key
- `~/.secrets/bw/` — Bitwarden mirror JSON per item (chmod 600)
- Environment mode: `DRY_RUN=true` enforced, `CONFIRM_LIVE=false` enforced

No Supabase, no Polymarket.com, no Chainlink, no ngrok, no live activation.

## Quick Start (dry-run)

```bash
cd /tmp/opencode/HydrogenBot
# venv already created at .venv
python trader.py --dry --interval 15    # Kalshi dry run cycle
python poly_us_trader.py --dry --interval 15   # Poly US dry run cycle
```

## Tested & Gates (commit 940ddb4)

All focused test suites pass on commit `940ddb4`:

- `tests/test_instance_lock.py`: 2 passed (single-instance lock per venue)
- `tests/test_dry_live_parity.py`: 12 passed (dry/live parity guards)
- `tests/test_config.py`: 17 passed (config validation, DRY_RUN mode)
- `tests/test_gates.py`: 77 passed (ATR, EV, time-decay, NO-only, fee gates)
- `tests/test_lint_core.py`: 1 passed

**Total: 109/109 passed** across all focused suites.

**No live trading**: `DRY_RUN=true` enforced by config and `KALSHI_CONFIRM_LIVE=false`,
`POLY_CONFIRM_LIVE=false`. No `--live` flag, no real orders, no real balances exposed.

## Services (dry-only, no live canary)

Run only the two standalone dry services; there is no supervisor process.

```bash
# Install dry services only (no live, no canary)
sudo install -m 0644 deploy/hydrogenbot-kalshi-dry.service /etc/systemd/system/
sudo install -m 0644 deploy/hydrogenbot-poly-us-dry.service /etc/systemd/system/
sudo install -m 0644 deploy/logrotate/hydrogenbot /etc/logrotate.d/

# Install unit drop-ins: deploy/dropins/<unit>.service/<name>.conf templates
# land in /etc/systemd/system/<unit>.service.d/ (a live-side edit without the
# matching template edit fails tests/test_hydrogenbot_units.py). The job-bridge
# base unit is installed by the operator; only its drop-ins ship in the repo.
sudo install -d -m 0755 /etc/systemd/system/hydrogenbot-kalshi-dry.service.d
sudo install -m 0644 deploy/dropins/hydrogenbot-kalshi-dry.service/*.conf /etc/systemd/system/hydrogenbot-kalshi-dry.service.d/
sudo install -d -m 0755 /etc/systemd/system/hydrogenbot-poly-us-dry.service.d
sudo install -m 0644 deploy/dropins/hydrogenbot-poly-us-dry.service/*.conf /etc/systemd/system/hydrogenbot-poly-us-dry.service.d/
sudo install -d -m 0755 /etc/systemd/system/hydrogenbot-job-bridge.service.d
sudo install -m 0644 deploy/dropins/hydrogenbot-job-bridge.service/*.conf /etc/systemd/system/hydrogenbot-job-bridge.service.d/
sudo install -m 0644 deploy/dropins/hydrogenbot-jobs.service/zz-backoff.conf /etc/systemd/system/hydrogenbot-jobs.service.d/
sudo install -m 0644 deploy/dropins/hydrogenbot-recorder-kalshi-depth.service/zz-l2-record.conf /etc/systemd/system/hydrogenbot-recorder-kalshi-depth.service.d/
sudo install -d -m 0755 /etc/systemd/system/cfb-spot-daemon.service.d
sudo install -m 0644 deploy/dropins/cfb-spot-daemon.service/10-credentials.conf /etc/systemd/system/cfb-spot-daemon.service.d/

# Enable (dry only, no live activation)
systemctl enable --now hydrogenbot-kalshi-dry.service
systemctl enable --now hydrogenbot-poly-us-dry.service
sudo systemctl daemon-reload
```

**MemoryMax=1G** in both dry services (matches the installed /etc/systemd/system
units, verified 2026-12-05; `tests/test_v2_units.py` pins the directive); no CPUQuota.

User-unit drop-ins (recorders run as `--user` units; install with no `sudo`):

```bash
# Install user-unit drop-ins: deploy/dropins-user/<unit>.service/<name>.conf
# templates land in ~/.config/systemd/user/<unit>.service.d/ (a live-side edit
# without the matching template edit fails tests/test_hydrogenbot_units.py).
# Harness (opencode-*) user drop-ins are out of scope; only evidence-plane
# (hydrogenbot-*) ones ship in the repo.
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-recorder-kalshi-depth.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-recorder-kalshi-depth.service/retention.conf ~/.config/systemd/user/hydrogenbot-recorder-kalshi-depth.service.d/
install -m 0644 deploy/dropins-user/hydrogenbot-recorder-kalshi-depth.service/zz-l2-record.conf ~/.config/systemd/user/hydrogenbot-recorder-kalshi-depth.service.d/zz-l2-record.conf
systemctl --user daemon-reload
systemctl --user restart hydrogenbot-recorder-kalshi-depth.service
# Poly-US recorder user drop-in:
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-recorder-poly-us.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-recorder-poly-us.service/roll300.conf ~/.config/systemd/user/hydrogenbot-recorder-poly-us.service.d/roll300.conf
# Job-bridge start-limit user drop-in:
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-job-bridge.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-job-bridge.service/zz-startlimit.conf ~/.config/systemd/user/hydrogenbot-job-bridge.service.d/
# Jobs start-limit user drop-in:
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-jobs.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-jobs.service/zz-startlimit.conf ~/.config/systemd/user/hydrogenbot-jobs.service.d/
# Kalshi-dry start-limit user drop-in:
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-kalshi-dry.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-kalshi-dry.service/zz-startlimit.conf ~/.config/systemd/user/hydrogenbot-kalshi-dry.service.d/
# Poly-US dry start-limit user drop-in:
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-poly-us-dry.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-poly-us-dry.service/zz-startlimit.conf ~/.config/systemd/user/hydrogenbot-poly-us-dry.service.d/
# Settlement recorder user drop-in:
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-recorder-settlement.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-recorder-settlement.service/roll300.conf ~/.config/systemd/user/hydrogenbot-recorder-settlement.service.d/roll300.conf
# Standby variant (no-op marker, same directory):
install -d -m 0755 ~/.config/systemd/user/hydrogenbot-recorder-kalshi-depth-standby.service.d
install -m 0644 deploy/dropins-user/hydrogenbot-recorder-kalshi-depth-standby.service/l2.conf ~/.config/systemd/user/hydrogenbot-recorder-kalshi-depth-standby.service.d/l2.conf
install -m 0644 deploy/dropins-user/hydrogenbot-recorder-kalshi-depth-standby.service/retention.conf ~/.config/systemd/user/hydrogenbot-recorder-kalshi-depth-standby.service.d/
systemctl --user daemon-reload
```

**Rollback**: restore the previous standalone service files.

## n8n Workflows (injected via `inject_n8n_workflows.py`)

Seven workflows injected into n8n via DB upsert (REST API returns 401 upstream):

- `superbot-backtest` — Parameter sweep backtest
- `superbot-collect` — Market data collection
- `superbot-trade` — Settlement processor (webhook -> SQLite PATCH)
- `superbot-monitor` — Position monitoring (ack-only)
- `superbot-coordinate` — Agent dispatch (task.request/ack protocol)
- `superbot-control` — Signed control commands (pause/resume/reduce caps)
- `superbot-digest` — Daily digest builder (scheduled locally by `superbot-jobs.timer`)

All webhooks are HMAC-signed per-identity (`SUPERBOT_WEBHOOK_SECRET_<SUFFIX>`). No Execute Command node (n8n 2.x default). Delivery via durable `event_outbox` in local SQLite with idempotency keys.

## GitHub Repository

- **Private**: `https://github.com/scienceguy/HydrogenBot` (verified PRIVATE, default branch `main`)
- **Remote**: configured in `/home/ubuntu/.local/share/opencode/worktree/global/hydrogenbot-n8n` (origin, fetch + push)
- **Code not pushed**: per directive, final integrated HEAD not validated and Beta has not approved service cutover

## Beta Review Checklist

- [x] pyproject.toml: coherent runtime deps, entrypoint modules, optional/test deps separated
- [x] trader.py + poly_us_trader.py imports verified in isolated venv
- [x] 109/109 focused tests pass (instance lock, dry-live parity, config, gates, lint)
- [x] No MemoryMax/CPUQuota in dry services
- [x] No secrets printed in any report or git
- [x] Tailscale auth status documented (browser SSO required, credentials absent)
- [x] n8n member invitation status (isPending: true, browser signup required)
- [x] Research workflow 1XVgov7q08Ne3FGl: 16 nodes, 15 connections, availableInMCP=true
- [x] Firecrawl: 6 parallel searches completed, all successful
- [x] Systemd services: dry-only, no live canary, rollback documented
- [ ] **Systemd service cutover**: requires Beta approval (no `systemctl enable` executed without approval)

**Artifacts on disk**: all in `/home/ubuntu/.local/share/opencode/worktree/global/hydrogenbot-n8n` (feat/integration lane), no main/lane edits.
