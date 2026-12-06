# Config-hash reference (DRY_REFERENCE_HASH)

What `DRY_REFERENCE_HASH` is, where the pins live, and how to re-verify them
without guessing. Companion to the G10 live-readiness gate (dry/live
config-hash parity, AGENTS.md section 12).

## 1. The one rule

`config.config_hash()` fingerprints the resolved trading config: every
UPPERCASE global in `config.py`, type-aware, with sets sorted so
`PYTHONHASHSEED` cannot move it. `config.py:_CONFIG_HASH_EXCLUDED` drops the
adapter/state/secrets (`DRY_RUN`, `DRY_REFERENCE_HASH`, `SUPERBOT_DATA_DIR`,
`SUPERBOT_LOCAL_DB_PATH`, `*_KEY*`, `*_SECRET*`, `*_TOKEN*`, ...), so a hash
change always means a material trading-config change.

`config.validate_config_parity()` compares the resolved hash against
`DRY_REFERENCE_HASH`: dry runs warn and continue, a live start refuses to run
on a mismatch.

## 2. Where the pins live

| Environment | Pin source | Value at 2026-12-05 (HEAD ed5494a) |
|---|---|---|
| kalshi dry | `/etc/systemd/system/hydrogenbot-kalshi-dry.service.d/control.conf` (root) | deployed `06daf767c8058a88`; a restart now produces `e1132fb506b1fdc4` |
| poly-us dry | `/etc/systemd/system/hydrogenbot-poly-us-dry.service.d/control.conf` (root) | deployed `b2898d3fdf6ff904`; a restart now produces `d0fbc2993f6bd0a8` |
| job bridge | none live yet | ships as `0832819076048050` in `deploy/dropins/hydrogenbot-job-bridge.service/zz-config-hash.conf` |

`deploy/config-hash.references` is the repo-side source of truth for all of
these. The repo `.env` also carries `DRY_REFERENCE_HASH=0832819076048050`
(corrected 2026-12-06: this table's earlier rows named 682d7b24705acc6f /
82e1b81edec9186f, which no longer match either the shipped conf or the repo
.env - MEASURED with `grep -n "^DRY_REFERENCE_HASH" .env` and by reading
deploy/dropins/hydrogenbot-job-bridge.service/zz-config-hash.conf, both now
0832819076048050),
the value behind gate G10; it is excluded from the
fingerprint itself and only fails `validate_config_parity()` on a live start.

## 3. Why a repo-side repro cannot rebuild the dry pins

Measured 2026-12-05 by recomputing each live unit's hash from its own
`/proc/<pid>/environ`: the delta between the pure repo `.env` baseline
(`682d7b24705acc6f` as of that measurement; the live repro now reports
`afe3150c706df75e`, which is the S-9 drift signal) and the live dry units is
**exactly five hash-moving keys**:

| Key | Origin | Readable without root |
|---|---|---|
| `LLM_EVAL_ENFORCE` | `/etc/hydrogenbot/llm.env` (0640 root:root) | no |
| `LLM_EVAL_FAIL_OPEN` | `llm.env`, overrides a `.env` value | no |
| `MAKER_MIN_SPOT_CUSHION_PCT` | `llm.env` | no |
| `BOT_STATE_HOST` | live `/etc/systemd/system/hydrogenbot-*.service` | yes |
| `LLM_CALIBRATION_FILE` | live base unit | yes |

So the only genuinely root-only inputs are three keys in one 184-byte file.
`llm.env`'s other keys (`NVIDIA_API_KEY`, `LLM_PROVIDER`,
`FINAL_MINUTE_PRICER_ENABLED`) are hash-neutral: `config_hash()` drops
key-bearing names and those two are not consumed by `config.py`.

That is why the honest reproductions are the two modes below. A third mode
(`--from-systemd`, replaying base unit + drop-ins + `EnvironmentFile`) is
deliberately not built: `--from-pid` already resolves the same environment,
and the root-only part is identical either way.

## 4. The pins are only reproducible while `.env` is unchanged

The dry units recorded `06daf767c8058a88` / `b2898d3fdf6ff904` at startup
(2026-12-04 13:43:39 and 13:44:55, journal: "Config hash ... matches dry
reference"). The untracked repo `.env` was rewritten at **20:49:30 UTC that
same day** - after both processes had already imported `config` - and `.env`
is not in git, so there is no diff to recover. Two consequences:

1. A recomputation from a live unit's `/proc` environ plus today's `.env`
   cannot reproduce the deployed pins, and never will again until the unit
   restarts and the drop-in is re-pinned.
2. Any `.env` edit silently invalidates every running unit's fingerprint. The
   hourly `config-hash-drift` job exists to make that loud.

Re-running the repro AFTER a `.env` edit is the only way to get the new pin;
`git log` cannot help, because `.env` is untracked.

## 5. Re-verify commands

```bash
cd /tmp/opencode/HydrogenBot

# the pure repo .env baseline (bridge pin) - no root needed
.venv/bin/python scripts/ops_env_hash_repro.py --from-env .env

# all four reference rows (root: the unit processes are non-dumpable, so even
# same-uid reads of /proc/<pid>/environ are denied)
sudo -n .venv/bin/python scripts/ops_env_hash_repro.py --check

# one live environment by hand
sudo -n .venv/bin/python scripts/ops_env_hash_repro.py \
  --from-pid "$(systemctl show -p MainPID --value hydrogenbot-kalshi-dry.service)"
```

`--check` recomputes every row and prints one JSON object
(`{"rows": [...], "drift": [...], "unverifiable": [...], "alert": bool,
"action": "none"}`). It **reads only**: it never edits `.env`, a unit, a
drop-in or the DB. It exits 1 on a real mismatch. A row it cannot read
(permission, unit not running) is reported as `unverifiable` with the exact
unblock command, never as drift.

## 6. The hourly job

`scripts/scheduled_jobs.py` JOBS row `config-hash-drift` runs
`scripts/ops_env_hash_repro.py --check` every 3600s. It is **alert-only**: on
a mismatch it emits an `operational.alert` through the durable outbox and
records it in `alert_history`; it never touches config. From the jobs unit
(`User=ubuntu`) the three pid rows are always `unverifiable`, so the job's
live signal is the bridge row - if `.env` moves, that row drifts and the
operator re-runs section 5 to get the new pin.

## 7. Closing gate G10

G10 fails while the deployed pins do not match what a restart produces. The
remediation is a root operator action, one unit at a time:

```bash
# per unit, after confirming the value with section 5
sudo -n install -m 0644 deploy/dropins/hydrogenbot-job-bridge.service/zz-config-hash.conf \
  /etc/systemd/system/hydrogenbot-job-bridge.service.d/zz-config-hash.conf
sudo -n systemctl daemon-reload
sudo -n systemctl restart hydrogenbot-job-bridge.service   # operator's call
```

then update `deploy/config-hash.references` in the same commit as the code
that changed the fingerprint. No agent installs these unprompted.