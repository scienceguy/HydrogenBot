# Security Notes — Kalshi SuperBot

## 1. Secret Exposure & Key Rotation Audit
- **Local database (the only database)**: There is no Supabase at HEAD (operator directive 2026-12-07), so the old instruction to load `SUPABASE_SERVICE_KEY` from `~/.secrets/supabase_service_key` is VOID and must not be followed. Nothing in the live path reads a remote-DB key. The local SQLite DB lives outside the repo at `$SUPERBOT_LOCAL_DB_PATH` (`/var/lib/hydrogenbot/kalshi_local_dry.db` on the dry unit, perms 0640, group `superbot`), and its directory is `drwxrwx---` - measured 2026-12-07.
- **Kalshi API Key & RSA Private Key**: The production Kalshi RSA key lives at `~/.secrets/kalshi_private.pem` (`chmod 600`) outside the repo. Pre-commit hooks (`scripts/install-pre-commit.sh`) block `.env`, `*.pem`, and staged key patterns.

## 2. Sensitive Committed Files Review
The following committed files from early development should be scrubbed or ignored in future clones:
- `logs/agent-autopilot/opencode/*`: Agent execution metadata logs.
- `data/cfb/20261110.jsonl`: Market snapshot data.
- `paper_state_precutover_2026-11-13.json`: Pre-cutover paper trading state snapshot.

## 3. Remediation Recommendations
1. Ensure the GitHub repository visibility is set to **Private**.
2. Run periodic scans using `trufflehog` or `gitleaks` prior to public releases.
3. If public release is ever required, use `git-filter-repo` to scrub historical `*.pem`, `*.env`, and legacy log snapshots.

## 4. In-Process Code Execution Hardening
- **MemPalace Task Sweep (`_handle_task`)**: Verified strictly log-only. The daemon logs received inbox events but never evaluates, executes, or shells out task payload bodies.

## 5. Verified by owner

Unverified — awaiting owner confirmation. Nothing below has been checked; every line is intentionally left empty. No dates, names, or confirmations are recorded here until the owner fills them in.

- [ ] Key rotated (date: ____, by: ____)
- [ ] Kalshi key visibility confirmed ____
- [ ] Polymarket key visibility confirmed ____
- [ ] GitHub secret scanning enabled ____
- [ ] Repository visibility confirmed Private ____
