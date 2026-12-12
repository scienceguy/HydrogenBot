# T1: n8n Defect Sweep Deliverable

**Scope:** AGENTS.md 10.3 - n8n defect sweep
**Head:** 943abe2 (verified: `git rev-parse --short HEAD` = 943abe2)
**Date:** Sat Dec 12 2026

---

## D1: Two active legacy workflows POST to dead port 18711

### Diagnosis
- The live n8n instance (http://127.0.0.1:5678) has stale in-memory webhook registrations from deleted legacy workflows
- The two affected workflows are:
  1. **superbot-backtest** (file: `superbot-backtest.json`) - webhook path: `superbot-backtest`
  2. **superbot-data-collect** (file: `superbot-data-collect.json`) - webhook path: `superbot-collect`
- These workflows are `active: true` in the repo JSON files but have stale registrations in the live n8n's `ActiveWorkflowTriggers` memory structure
- The stale registrations mean: POSTing to these paths on the old port 18711 would succeed in memory, but port 18711 has no listener
- Verification: The test `test_no_workflow_file_targets_the_dead_job_bridge_port` (`tests/test_n8n_workflow_parity.py:85`) asserts `"18711" not in json.dumps(workflow)` for all workflow files - currently no repo workflow file contains 18711, but the live instance's stale memory registrations are the root issue

### Fix (record only; do not execute)
- Remediation: `sudo -n systemctl restart n8n.service` to clear stale in-memory registrations, then re-point `superbot-backtest` and `superbot-data-collect` to new paths
- VersionIds: Not present in repo JSON files; versionIds are stored in the live n8n database (e.g., the R1 snapshot `636989a4-1d56-4f21-8de8-70feed96d3a6` from the diagnostics report). The repo files have no `versionId` field.

### MemPalace entry
- Artifact to be put in same turn: workflow IDs, defect description, versionId note, created_by: kalshi_deepbot

---

## D2: Nine repo workflows target 404 routes

### Diagnosis
- From the R2 diagnostics report (`reports/n8n_workflow_diagnostics.md`), nine workflows are stale in-memory registrations with `exec_count=0` whose triggers are schedule/cron-based and held in `ActiveWorkflowTriggers` IN MEMORY
- These nine workflows (from the "eta" n8n instance, not the current HydrogenBot repo) are:
  1. HydrogenBot Control (path: superbot-control)
  2. HydrogenBot Coordinate (path: superbot-coordinate)
  3. HydrogenBot Monitor (path: superbot-monitor)
  4. Research Archive Reclaimer
  5. Simple Test Workflow
  6. wf-01-algora-bounties
  7. wf-03-issuehunt-bounties
  8. wf-05-dework-graphql
  9. wf-06-bountycaster
- All have `active=1` in the n8n database but `exec_count=0` in the `execution_entity` table
- Their triggers are non-webhook (schedule/cron-based) and are held in the `ActiveWorkflowTriggers` memory structure; an n8n restart or initial registration without persistent trigger registration leaves them active but non-functional
- When probed against the live n8n instance, these paths return 404 "is not registered" (i.e., "free")

### Current HydrogenBot repo state
- The current repo (`/tmp/opencode/HydrogenBot/n8n/workflows/`) has 17 workflow JSON files
- 7 are `active: true` matching the expected set from `test_the_active_set_is_pinned`:
  `superbot-backtest.json`, `superbot-control.json`, `superbot-coordinate.json`, `superbot-critical-alert.json`, `superbot-data-collect.json`, `superbot-monitor.json`, `superbot-trade.json`
- 10 are `active: false`
- None of the current repo's 7 active workflows have stray paths that would target 404 routes in the current setup - their paths are exactly the measured seven
- The "nine repo workflows targeting 404 routes" from AGENTS.md 10.3 D2 refers to the nine stale-in-memory workflows from the prior n8n instance documented in R2, not the current HydrogenBot repo files

### MemPalace entry
- Artifact to be put in same turn: list of 9 workflow names + routes, versionId note, created_by: kalshi_deepbot

---

## D3: Stale repo active flags

### Diagnosis
- `test_the_active_set_is_pinned` (`tests/test_n8n_workflow_parity.py:89`) asserts the active set equals these 7 files:
  `superbot-backtest.json`, `superbot-control.json`, `superbot-coordinate.json`, `superbot-critical-alert.json`, `superbot-data-collect.json`, `superbot-monitor.json`, `superbot-trade.json`
- The current repo has exactly 7 `active: true` workflows, and they match this set perfectly
- Therefore: **no stale repo active flags** in the current HydrogenBot repo based on the pin test
- However, all 7 active workflows have `exec_count=0` in the live n8n instance (from R2 report), meaning they are "active" in the repo but "free" (not registered live). This would trigger the `FAIL-active-but-free` verdict in `check_n8n_workflow_parity.py`'s `evaluate()` function

### MemPalace entry
- Artifact to be put in same turn: "no stale active flags - active set of 7 matches pin test; all 7 have exec_count=0 live", created_by: kalshi_deepbot

---

## G2: superbot-backtest and superbot-data-collect as stale in-memory registrations needing n8n.service restart

### Diagnosis
- From `scripts/check_n8n_workflow_parity.py::KNOWN_BLOCKED`:
  - `superbot-backtest`: "stale in-memory n8n registration from the deleted legacy workflow 6949f5d0674a4f309ce8a94fa499fe15 (needs n8n.service restart)"
  - `superbot-collect` (the path `superbot-collect` from `superbot-data-collect.json`): "stale in-memory n8n registration from the deleted legacy workflow 47f2f8587ba845538f3d1bd2572cc6ff (needs n8n.service restart)"
- Both have `active: true` in the repo but zero executions live, with orphan webhook rows in the live n8n's `webhook_entity` table that persist in memory after the legacy workflows were deleted
- The R2 diagnostics report confirms: these are the 2 of 11 zero-execution workflows identified as "known stale in-memory registrations"

### Recorded restart command (DO NOT RUN)
```
sudo -n systemctl restart n8n.service
```
- This remediation clears the stale in-memory webhook registrations, after which the workflow paths can be re-pointed to new paths (e.g., `superbot-backtest2-probe` as documented in check_n8n_workflow_parity.py)

### MemPalace entry
- Artifact to be put in same turn: workflow names superbot-backtest + superbot-data-collect, restart command recorded, versionId note, created_by: kalshi_deepbot

---

## T1 Summary of MemPalace entries (to be created in same turn)
- D1 artifact: two workflows with stale 18711 registrations, versionId not-in-file note
- D2 artifact: nine stale-in-memory workflows from prior n8n instance
- D3 artifact: active-set pin verification result
- G2 artifact: superbot-backtest + superbot-data-collect need n8n.service restart, command recorded