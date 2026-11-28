# Baseline verification status

Date: 2026-11-28

## Status: KNOWN RED - WORKTREE FIXES REQUIRED

This cleaned snapshot is being imported with its measured failing verification
status. It is not a validated-baseline, production-readiness, live-readiness, or
publication-readiness claim. The failures must be addressed in separate git
worktrees, followed by fresh green verification and the required reviews,
before anything is published or deployed.

At measurement time, Git HEAD context was an unborn initial import on `main`.
There was no prior commit SHA to record. The import commit created with this
document records the measured-red starting point; it does not change that
status.

## Environment and security

- Python: 3.12.3 from repository-local `.venv`.
- Dependencies: `PIP_DISABLE_PIP_VERSION_CHECK=1 .venv/bin/python -m pip install -r requirements.txt` exited 0.
- Local configuration/state was moved outside the repository and was not staged.
- `.venv`, `.superpowers`, logs, caches, and local runtime data are excluded from the import.
- Redacted gitleaks 8.18.2 no-git scan exited 0 with zero findings.
- No trader, venue, live-order, account, or other live network command was run.

## Source gate results

| Command | Exit | Result |
|---|---:|---|
| `.venv/bin/python scripts/verify_source.py --all` | 0 | PASS; `all clean` |
| `.venv/bin/python scripts/verify_compiles.py --all` | 0 | PASS; `all clean` |
| `.venv/bin/python scripts/verify_undefined.py --all` | 1 | FAIL; findings in `trader.py` |
| `.venv/bin/python scripts/verify_operators.py` | 0 | PASS; `all clean` |

The exact `verify_undefined` findings were:

```text
trader.py:2573:68: UndefinedLocal local variable 'e' defined as a builtin referenced before assignment
trader.py:2188:67: UndefinedName undefined name 'kill_switch'
trader.py:2188:32: UndefinedName undefined name 'kill_switch'
1 file(s) with findings
```

The gate printed the `UndefinedLocal` finding at line 2573 six times.

The conditional orchestrator `py_compile` and momentum-maker `unittest`
commands were not run under the original task contract because the baseline
gates were not green. No passing claim is made for those commands.

## Full pytest result

Command:

```sh
.venv/bin/python -m pytest tests/ -q --tb=short
```

Result: exit 1; **30 failed, 1648 passed, 10 skipped, 41 warnings** in 222.53
seconds.

Failure categories:

1. Static core quality: `tests/test_lint_core.py` failed alongside the
   `verify_undefined` gate.
2. Top-up and exit behavior: four `tests/test_b13_top_up.py` tests and four
   `tests/test_exit.py` tests failed.
3. Dry-run growth simulation: six `tests/test_dryrun_growth_sim.py` tests
   failed.
4. Order-path behavior and instrumentation: two `tests/test_l6_order_path.py`
   tests failed.
5. Cleaned preset packaging: one
   `tests/test_momentum_maker_e2e.py::TestMomentumMakerE2E::test_preset_env_file_exists_and_has_required_keys`
   test failed after the required relocation of `.env.momentum_maker`.
6. Webhook authentication: one `tests/test_n1_webhook_auth.py` test failed.
7. Polymarket US trader behavior: seven `tests/test_poly_us_trader.py` tests
   failed. These were offline unit tests; no live command was run.
8. Trader behavior: four `tests/test_trader.py` tests failed.

The exact 30 failed test names and full tracebacks are in the ignored report
and log paths listed below.

## Ignored detailed evidence

These paths are local coordination evidence, not part of the commit or a clone:

- `.superpowers/sdd/2026-11-28-hydrogenbot-rebrand/task-1-report.md`
- `.superpowers/sdd/2026-11-28-hydrogenbot-rebrand/verify-undefined.log`
- `.superpowers/sdd/2026-11-28-hydrogenbot-rebrand/pytest-full.log`
- `.superpowers/sdd/2026-11-28-hydrogenbot-rebrand/gitleaks-no-git.log`
- `.superpowers/sdd/2026-11-28-hydrogenbot-rebrand/gitleaks-no-git.json`

## Required next step

Create separate worktrees from the recorded import, diagnose and fix the red
categories with focused tests, then rerun all required source gates, full
pytest, and applicable orchestrator checks. Do not publish, deploy, enable live
trading, or describe the baseline as validated until fresh evidence is green
and all required reviews are complete.
