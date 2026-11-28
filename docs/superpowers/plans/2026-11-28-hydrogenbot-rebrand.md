# HydrogenBot Rebrand and Dry-Run Deployment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish a cleaned HydrogenBot rebrand privately and run isolated persistent-balance dry-run services.

**Architecture:** Preserve the archive's trading logic and venue terminology. Change generic project identity and operational resources only, isolate all persistent state from SuperBot, and gate publication/deployment on independent review and the orchestrator's static/unit/dry-run checks.

**Tech Stack:** Python >=3.10, pytest, systemd, SQLite/JSON dry-run state, git, GitHub CLI.

**Spec:** `/tmp/opencode/HydrogenBot-design.md` and `ORCHESTRATOR_GUIDE.md` through Step 4 only.

## Global Constraints

- Private `scienceguy/HydrogenBot`, default branch `main`.
- No live trading or live canary; existing SuperBot services and `/opt/superbot` remain untouched.
- No credentials, local runtime state, raw balances, or account identifiers in git or MemPalace.
- One logical change per commit; run required source gates and tests before commits.
- Independent review is required for money-path diffs.
- ASCII only in edited files.

## Review Focus

- Removed local files must not remain in any pushed commit; verify with git history and secret scans.
- Renaming must not alter Kalshi/Polymarket protocol fields or order behavior; verify focused tests and independent diff review.
- HydrogenBot services must not share SuperBot state, locks, ports, or unit names; verify unit settings and runtime paths.
- Persistent dry-run balances must survive restart; verify state across a controlled service restart without printing balances.
- The remote must be private and match local HEAD; verify with GitHub API and git refs.

---

### Task 1: Safe baseline

**Files:**
- Remove before first commit: `.env.momentum_maker`, `local_data/bid_hist_dry.json`, `paper_state.json.bak.1794554138`
- Create: `.venv/` locally only (ignored)

- [ ] Confirm the independent security audit and redacted gitleaks scan found no live credentials.
- [ ] Remove local configuration/state artifacts and verify ignore rules cover them.
- [ ] Create an isolated Python environment and run the four source gates plus full pytest.
- [ ] Initialize `main` and commit `chore: import cleaned HydrogenBot snapshot`.

### Task 2: HydrogenBot rebrand

**Files:**
- Modify: `pyproject.toml`, `README.md`, `ORCHESTRATOR_GUIDE.md`, `AGENTS.md`, generic operational configuration and affected tests
- Preserve: venue/API identifiers and trading logic

- [ ] Add/update focused tests for HydrogenBot metadata, paths, identities, and service names; confirm they fail before implementation where practical.
- [ ] Apply the minimal coherent rebrand and update `AGENTS.md` to current authority and safety rules.
- [ ] Run ASCII checks, focused tests, all source gates, and full pytest.
- [ ] Obtain independent review of any money-path diff.
- [ ] Commit `refactor: rebrand project as HydrogenBot`.

### Task 3: Documentation cleanup

**Files:**
- Remove: historical `AGENT_TASKSv*`, handoff/review/audit/forecast artifacts and stale reconciliation documents identified by the docs reviewer
- Keep/update: current setup, security, compliance, evaluation, operator, orchestrator, and runbook documentation

- [ ] Remove obsolete internal documents without deleting current operational guidance.
- [ ] Verify documentation references and run source gates/full pytest.
- [ ] Commit `docs: remove obsolete internal reports`.

### Task 4: Isolated dry-run deployment

**Files:**
- Create/modify: `deploy/hydrogenbot-*.service`, dry-run environment example, focused service/path tests

- [ ] Add tests proving HydrogenBot unit names, `/opt/HydrogenBot`, isolated `/var/lib/hydrogenbot` state, dry mode, and no conflicting job bridge.
- [ ] Implement the smallest service/configuration changes needed for separate Kalshi and Polymarket US dry-run state.
- [ ] Run source gates, full pytest, and the orchestrator's static and 16-test momentum-maker checks.
- [ ] Commit `feat: add isolated HydrogenBot dry-run services`.

### Task 5: Publish and operate

- [ ] Run a final redacted secret scan and independent whole-diff review.
- [ ] Create private `scienceguy/HydrogenBot`, push `main`, and verify remote/local commit equality.
- [ ] Deploy to `/opt/HydrogenBot`, install only HydrogenBot dry-run units, and leave SuperBot units untouched.
- [ ] Run `KALSHI_MODE=momentum_maker DRY_RUN=true python3 trader.py --cycle-limit 10`; stop on failure.
- [ ] Start/restart HydrogenBot services and verify state persistence and existing SuperBot service health.
- [ ] File non-secret evidence and close the goal.
