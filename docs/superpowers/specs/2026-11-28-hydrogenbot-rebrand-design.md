# HydrogenBot Repository, Rebrand, and Dry-Run Design

Date: 2026-11-28

## Intent

Turn the supplied `HydrogenBot.zip` working-tree snapshot into a coherent private project named HydrogenBot, publish it as `scienceguy/HydrogenBot`, and operate an isolated dry-run deployment with persistent balances. The user explicitly approved the expanded design and authorized logical git commits for all changes.

## Goals

- Create a private GitHub repository with `main` as the default branch.
- Remove the `kalshi_deepbot-main/` archive wrapper.
- Rebrand user-facing project identity, Python package metadata, generic service/workflow names, and operational paths to HydrogenBot without renaming venue/API concepts.
- Remove real credentials if found, non-example environment configuration, local runtime state/backups, and obsolete historical audit/task/handoff material.
- Preserve operator-relevant setup, security, compliance, evaluation, and runbook documentation.
- Install HydrogenBot-specific dry-run services alongside the existing SuperBot services without stopping or modifying those services.
- Use separate HydrogenBot state directories and databases; verify balances survive process/service restart.
- Run source gates, tests, and credential-free dry-run smoke checks; record evidence.
- Make logical git commits for each coherent change and publish the verified result.

## Non-goals and anti-goals

- No live trading, real order submission, risk-limit relaxation, or strategy/edge changes.
- No changes to the existing `/opt/superbot` checkout, its services, or its persistent state.
- No wholesale renaming of Kalshi, Polymarket, BRTI, API field names, or external protocol identifiers.
- No claim of production/live readiness or profitable performance.
- No uncommitted product changes left behind intentionally.

## Constraints

- Source archive: `/tmp/opencode/uploads/58ae965853f7d/HydrogenBot.zip`.
- GitHub owner/repository: `scienceguy/HydrogenBot`; visibility: private.
- Existing `superbot-dry` and `poly-us-dry` services remain running and untouched.
- Never print or publish credential values. Any suspected live credential blocks publication until removed or confirmed safe.
- Use dry-run mode only. Missing market data means no trade.
- Do not install the archive's n8n/job-bridge services where they would contend for existing loopback ports or workflow identities.
- Service installation is explicitly authorized; live execution is not.

## Approaches

1. **Exact snapshot import only.** Fastest, but preserves old branding, internal documents, and local state and does not meet the expanded request. Rejected.
2. **Coherent rebrand plus isolated dry-run deployment (selected).** Rename generic project identity and operational resources, remove obsolete/local-only material, preserve venue terminology and trading logic, then verify and publish. This meets the request with bounded changes.
3. **Full rewrite/rearchitecture.** Could produce a cleaner project but would create unnecessary risk and delay and was not requested. Rejected.

## Implementation design

### Staging and repository

- Validate archive paths before extraction.
- Work in `/tmp/opencode/HydrogenBot` during inspection and initial edits, with the single archive wrapper stripped.
- Initialize `main`; make separate commits for the pristine import, cleanup, rebrand, isolation/service configuration, and verification-fix changes if needed.
- Create the private remote only after secret and validation checks pass; push the committed history and verify remote/local commit equality.

### Rebrand

- Use `HydrogenBot` in README and operator-facing text.
- Use `hydrogenbot` for Python distribution metadata where present.
- Use `hydrogenbot-*` for new systemd service names and HydrogenBot-specific operational resources.
- Use `/opt/HydrogenBot` as the deployed checkout and `/var/lib/hydrogenbot` for persistent dry-run state where the application's configuration supports it; otherwise use the smallest code/configuration change that provides equivalent isolation.
- Preserve `KALSHI_*`, Polymarket, and other external names. Generic `SUPERBOT_*` names may be renamed only with corresponding code, tests, and documentation updates.
- Keep the existing MemPalace shared palace; use a HydrogenBot-specific agent identity only if the code supports it without creating another palace.

### Cleanup

- Remove `.env.momentum_maker`, runtime JSON history/state backups, and other machine-local artifacts from the imported tree.
- Keep `.env.example` and ensure it contains placeholders only.
- Remove historical `AGENT_TASKSv*`, old handoff/review/audit/forecast artifacts, and stale task reconciliation documents.
- Keep and update `README.md`, `AGENTS.md`, security/compliance notes, evaluation protocol, live-readiness/operator guidance, and current operational runbooks where accurate.
- Do not add a public license; the repository remains private.

### Validation

- Run a dedicated secret scan if available plus targeted manual review; do not display detected values.
- Run the archive's source verification scripts and Python compile checks.
- Run the pytest suite in an isolated environment using the available compatible Python/dependencies; do not execute live commands.
- Add or update focused tests for changed branding, state isolation, and service paths.
- Use independent subagent review for money-path diffs and final publication readiness.

### Dry-run services and persistence

- Install only the minimal dry-run trader services needed for Kalshi and Polymarket US, named for HydrogenBot.
- Give them dedicated working directory, environment file, state/database namespace, and logs. Do not share the SuperBot SQLite databases or JSON state.
- Leave existing SuperBot services and timers enabled and running.
- Do not install a second job bridge on the existing allowlisted port and do not activate duplicate n8n workflows.
- Start in dry mode, observe clean startup and at least one cycle, restart each new service, and verify its dry-run balance/state persists across restart.
- Record service status and persistence evidence without storing secrets or raw real balances in MemPalace.

## Builder discretion

The builder may choose exact documentation deletion lists, test filenames, environment-file keys, and unit hardening details consistent with the archive's existing conventions. Any unexpected live-order path, real credential, port/data conflict, or need to stop an existing service is a blocker requiring human review.
