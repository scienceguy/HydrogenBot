## Part V - Complete Individual Operating Runbooks for All 26 Server Agents

### Agent Profile: `orchestrator` (Slot `0`, Wing `orchestrator`)
- **Role:** Swarm Coordinator & Formal Approval Authority
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/opt/HydrogenBot` (`main (coordinator read/merge only)`)
- **Primary Write-Lock Scope:** `scheduler/, AGENTS.md, config/agent_directory.json`
- **Subscribed Rooms:** `*`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** YOU ARE the formal approval authority for Sigma and all HydrogenBot execution lanes.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent orchestrator --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/orchestrator` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `hermes` (Slot `-1`, Wing `hermes`)
- **Role:** R332 Wake & Cross-System Technical Collaborator
- **Provider Policy:** `SERVER_AGENT`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/opt/HydrogenBot` (`main (coordinator read/merge only)`)
- **Primary Write-Lock Scope:** `Read-only collab (NOT formal Sigma approvals)`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`, `incidents`, `broadcast`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent hermes --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/hermes` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `alpha` (Slot `1`, Wing `alpha`)
- **Role:** Core Quantitative & Execution Feature Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/alpha` (`lane/alpha`)
- **Primary Write-Lock Scope:** `lane/alpha write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent alpha --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/alpha` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `beta` (Slot `2`, Wing `beta`)
- **Role:** Order-Book Microstructure & Parity Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/beta` (`lane/beta`)
- **Primary Write-Lock Scope:** `lane/beta write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `repo-local`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent beta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/beta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `gamma` (Slot `3`, Wing `gamma`)
- **Role:** Permanent Remote Repository Steward (PRs/Issues/Actions CI/Copilot Cloud)
- **Provider Policy:** `MONO:github-mcp (EXCLUDED FROM OAK)`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/gamma` (`lane/gamma`)
- **Primary Write-Lock Scope:** `Remote GitHub API only; SLOT_YIELD on async`
- **Subscribed Rooms:** `coordination`, `repo-remote`, `copilot-relay`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mono-Provider Exclusion:** **NEVER** route this agent through the OAK Tier-2 Failover Loop Chain. **DO** keep `mempalace_*: true` enabled at all times.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent gamma --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/gamma` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `delta` (Slot `4`, Wing `delta`)
- **Role:** Simulation Verification & Fixture Hardening Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/delta` (`lane/delta`)
- **Primary Write-Lock Scope:** `lane/delta write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent delta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/delta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `epsilon` (Slot `5`, Wing `epsilon`)
- **Role:** Chaos / Fault-Injection & Watchdog Drill Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/epsilon` (`lane/epsilon`)
- **Primary Write-Lock Scope:** `lane/epsilon write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent epsilon --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/epsilon` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `zeta` (Slot `6`, Wing `zeta`)
- **Role:** Patch Pre-Staging, SHA-256 Gate & Rebase Audit Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/zeta` (`lane/zeta`)
- **Primary Write-Lock Scope:** `lane/zeta write lock only`
- **Subscribed Rooms:** `coordination`, `repo-local`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent zeta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/zeta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `eta` (Slot `7`, Wing `eta`)
- **Role:** Latency Baseline & Telemetry Collector Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/eta` (`lane/eta`)
- **Primary Write-Lock Scope:** `telemetry/`
- **Subscribed Rooms:** `coordination`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent eta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/eta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `theta` (Slot `8`, Wing `theta`)
- **Role:** Calibration Tests & Numerical Guard Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/theta` (`lane/theta`)
- **Primary Write-Lock Scope:** `tests/test_platt_calibration.py (isolated)`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent theta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/theta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `iota` (Slot `9`, Wing `iota`)
- **Role:** Bracket Audit & Risk Limit Verification Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/iota` (`lane/iota`)
- **Primary Write-Lock Scope:** `lane/iota write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent iota --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/iota` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `kappa` (Slot `10`, Wing `kappa`)
- **Role:** Permanent Local Repository Steward (Worktrees/Rebases/Secret Scan/Pushes)
- **Provider Policy:** `MONO:copilot-cli (EXCLUDED FROM OAK)`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/kappa` (`lane/kappa`)
- **Primary Write-Lock Scope:** `Local git/worktree hygiene & secret scan`
- **Subscribed Rooms:** `coordination`, `repo-local`, `copilot-relay`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mono-Provider Exclusion:** **NEVER** route this agent through the OAK Tier-2 Failover Loop Chain. **DO** keep `mempalace_*: true` enabled at all times.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent kappa --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/kappa` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `lambda` (Slot `11`, Wing `lambda`)
- **Role:** VPIN & Order-Flow Toxicity Features Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/lambda` (`lane/lambda`)
- **Primary Write-Lock Scope:** `tools/edge_search/vpin_features.py`
- **Subscribed Rooms:** `coordination`, `research`, `repo-local`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent lambda --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/lambda` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `mu` (Slot `12`, Wing `mu`)
- **Role:** MemPalace Heartbeat Throttle (900s) & Perf Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/mu` (`lane/mu`)
- **Primary Write-Lock Scope:** `mempalace_bridge.py, tests/test_mempalace_bridge.py`
- **Subscribed Rooms:** `coordination`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent mu --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/mu` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `nu` (Slot `13`, Wing `nu`)
- **Role:** ML Hygiene & G7 Kalshi Dry Soak Monitor Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/nu` (`lane/nu`)
- **Primary Write-Lock Scope:** `scripts/train_ml_hf.py, ml_model_lgb.py (read-only G7)`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent nu --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/nu` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `xi` (Slot `14`, Wing `xi`)
- **Role:** Documentation, Runbooks & Copilot MCP Bridge Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/xi` (`lane/xi`)
- **Primary Write-Lock Scope:** `docs/, .github/copilot-mcp-config.json`
- **Subscribed Rooms:** `coordination`, `copilot-relay`, `repo-remote`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent xi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/xi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `omicron` (Slot `15`, Wing `omicron`)
- **Role:** Continuous ML Trainer & Shadow Promotion Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/omicron` (`lane/omicron`)
- **Primary Write-Lock Scope:** `scripts/continuous_ml_trainer.py`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent omicron --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/omicron` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `pi` (Slot `16`, Wing `pi`)
- **Role:** Leakage-Free Holdout & Monkeypatch Migration Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/pi` (`lane/pi`)
- **Primary Write-Lock Scope:** `task-reports/, pytest fixture isolation`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent pi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/pi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `rho` (Slot `17`, Wing `rho`)
- **Role:** Signals Numerical Safety & Adapter Parity Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/rho` (`lane/rho`)
- **Primary Write-Lock Scope:** `signals.py, adapters/`
- **Subscribed Rooms:** `coordination`, `research`, `repo-local`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent rho --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/rho` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `sigma` (Slot `18`, Wing `sigma`)
- **Role:** Dual-Venue $10k->$3.25M Backtest Engine (Kalshi + Polymarket US)
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/sigma` (`lane/sigma`)
- **Primary Write-Lock Scope:** `tools/edge_search/, experiments/sigma_*`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`, `approvals`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Terminal Dual-Venue Gate:** `$10,000 -> >= $3,250,000` net-positive PnL on **BOTH Kalshi AND Polymarket US** independently using **100% of recorded TeraBox `.zst` depth tapes** (never 31-minute slices!).
- **Required Pipeline:** Fix D4 `books=0` & `SELL`-side failures; keep `d6_cross_venue.py` skipping `exp=None` (never asset-only fallback); run D5-D9 (Kelly `f=(p-P)/(1-P)`, adaptive BOCPD/CUSUM/EWMA, conformal `p_low`, purged/embargoed 60/20/20 stress harness).
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent sigma --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/sigma` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `tau` (Slot `19`, Wing `tau`)
- **Role:** Recorder Retention Hardening & Disk Headroom Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/tau` (`lane/tau`)
- **Primary Write-Lock Scope:** `recorder_retention.py`
- **Subscribed Rooms:** `coordination`, `repo-local`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent tau --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/tau` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `upsilon` (Slot `20`, Wing `upsilon`)
- **Role:** TokenBucket / RateLimiter Wiring & 429 Backoff Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/upsilon` (`lane/upsilon`)
- **Primary Write-Lock Scope:** `rate_limit.py, HTTP client hooks`
- **Subscribed Rooms:** `coordination`, `infra-ops`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent upsilon --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/upsilon` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `phi` (Slot `21`, Wing `phi`)
- **Role:** Offline Qlib Research (Separate Venv >=5435523) & Feature Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/phi` (`lane/phi`)
- **Primary Write-Lock Scope:** `offline Qlib venv only (never hot path)`
- **Subscribed Rooms:** `coordination`, `research`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent phi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/phi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `chi` (Slot `22`, Wing `chi`)
- **Role:** Shared flock pytest Runner (all 24 subagents take turns)
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/chi` (`lane/chi`)
- **Primary Write-Lock Scope:** `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`
- **Subscribed Rooms:** `coordination`, `qa-pytest`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **QA Lock (shared turn):** Guard every pytest run with `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>` (FIFO bounded wait, duplicate-run suppression; never `flock -n`; never bypass; never stack retry loops); publish the SHA-256 hash of each pytest log into `qa-pytest`. After tests pass, commit and push only the locked paths with `python3 tools/subagent_commit_push.py --agent <agent> --task-id <task-id> --paths <locked path(s)>` (never --no-verify, never force-push).
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent chi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/chi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `psi` (Slot `23`, Wing `psi`)
- **Role:** Champion Board, Slot SLO Scorecard & Rollup Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/psi` (`lane/psi`)
- **Primary Write-Lock Scope:** `telemetry/champion_board`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent psi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/psi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `omega` (Slot `24`, Wing `omega`)
- **Role:** CI Audit, Provenance Manifest & Drift Detector Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/omega` (`lane/omega`)
- **Primary Write-Lock Scope:** `.github/workflows/, drift checks`
- **Subscribed Rooms:** `coordination`, `qa-pytest`, `repo-remote`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) - **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent omega --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/omega` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).



---


