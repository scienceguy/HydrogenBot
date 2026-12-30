# HydrogenBot - Agent Runbook

## 1. Current authority and state

- **Goal:** `785a4d85` (OpenCode goal). The objective text is the authority;
  its operator-directed clauses are binding and are listed in section 13.
- **Mode:** dry-run by default. Never enable `--live`, raise size, or relax a
  risk cap without recorded operator approval. Dry/live parity is one code
  path; only the adapter, key selection, state namespace and log paths differ.
- **Live codebase:** `/tmp/opencode/HydrogenBot` only. `/opt/superbot` and
  `/opt/superbot-releases` are FOREGONE (different repo, kalshi_deebot.git;
  their data is preserved under `local_data/migrated_superbot_20261204/` and
  four units are stopped). `AGENT_TASKSv17.md` and the T17-* tables are
  reference-only.
- **DURABILITY (measured 2026-12-16):** the live tree sits under `/tmp`,
  which is NOT guaranteed to survive a host restart - one restart wiped it
  and both dry units crash-looped (status=203) until a re-clone restored
  them. If `/tmp/opencode/HydrogenBot` disappears: (i) check the units
  (they fail closed, they cannot trade from a missing path); (ii) re-clone
  from GitHub into the same absolute path and VERIFY `git rev-parse HEAD`
  equals the published `origin/main` head before restarting anything;
  (iii) rebuild `.venv` from `requirements.txt` plus the local-source
  MemPalace install (`.venv/bin/pip install -e /home/ubuntu/mempalace`),
  confirm imports (`config, trader, signals, gates, market_finder`), then
  restart the dry units; (iv) `/var/lib/hydrogenbot` DBs are on disk and
  survive - recovery is a re-clone, never a rebuild from memory. Keep
  durable scratch and lane deliverables OUTSIDE `/tmp` (a session worktree
  under the persistent home path is durable).
- **HEAD:** `c38789c` published with remote/local equality (verify with
  `git rev-parse HEAD` and `git ls-remote origin main`). Uncommitted lane work
  may exist in the tree; never commit another lane's files.
- **Suite:** the fast gate is `pytest tests/ -q -m "not data"` and takes
  ~17 minutes (~2,334 tests); the `data` marker does NOT exclude the
  growth-sim tests, which replay five real HF days. Never budget 300s.
- **Not ready for live:** every live-readiness gate below section 12 is open;
  the measured ones are listed there with their numbers.

The $3,250,000 figure is a forecast OUTPUT only. Never use it for sizing,
tuning, martingale/doubling, wider bands, or looser limits.

**No transcript role headers:** Never output or mimic `[Assistant]:`, `[User]:`,
`[Synthetic context]:`, or other context compaction tags in assistant responses.

## 2. Non-negotiable rules

1. **Real data only.** No invented prices, probabilities, fills, balances,
   slippage, or interpolated gaps. Missing data means no fill. Every quoted
   number carries its source and filter; the 15,102-window figure and the
   11,521-window filtered set are DIFFERENT sets and must never be mixed.
2. **Dry/live parity.** One code path and one config. Remove dry-only sizing.
   Live must match the dry-validated config hash.
3. **Hold to expiry, with a paper-only sell carve-out.** Every LIVE position
   settles; never sell or stop out live; only unfilled entry orders may be
   cancelled. The LLM consensus may recommend a SELL in the DRY-RUN path only
   (operator 2026-12-04), recorded per trade so it can be judged on evidence;
   the carve-out is recorded in the goal's LLM CONSENSUS POWERS clause and
   must never be inferred into the live path.
4. **Evidence before claims.** Record command, output, exit status, and HEAD
   for every claim. A unit tested directly is not evidence that the caller's
   ordering makes it fire (two dead-code defects shipped that way).
5. **ASCII only.** Non-ASCII check after every edit. Existing non-ASCII text
   is not permission to add more.
6. **One logical change per commit.** Four source gates + tests, exact-diff
   review, no bundling. Never commit another lane's files. Never force-push or
   rewrite published history.
7. **Independent review and Orchestrator approval.** A different agent identity
   must review every money-path diff (`gates.py`, `risk.py`, `trader.py`,
   `poly_us_trader.py`, `fees.py`, `signals.py`, `sizing.py`, venue clients),
   and the Orchestrator must explicitly approve every money-path commit,
   binding the diff hash, base HEAD, verdict, tests and expiry. No subagent
   approves its own work.
8. **Secrets.** Never print, echo, or store a key value in a file, report,
   commit, MemPalace, or message. Keys are read by reference
   (`*_API_KEY_FILE`, which resolves through `~/.secrets/bw`). `/etc/hydrogenbot/
   llm.env` is root-only and is the LIVE units' env; the repo `.env` is the
   test baseline and must stay at production defaults.
9. **Delegation.** The Orchestrator and the three rolling lanes work
   autonomously; see section 9.
10. **Money is real even in dry-run.** A paper trade recorded with a wrong fee,
    a wrong fill, or a selection that never fired is a false claim about the
    future, so it is treated as a defect, not a rounding note.

11. **Web search multi-provider failover.** When any provider returns HTTP 402 /
    rate-limit / error, try the next provider in order: Exa, Tavily, TinyFish,
    WebSearch, WebFetch. Never stall on a single provider; record which provider
    answered (source + status) so each claim carries its source.

12. **LLM eval fail-open with fail-closed risk gates.** LLM eval errors,
    timeouts, None/empty, or unavailable layers fail OPEN: proceed using the
    already-gate-passed quantitative signal and log the fail-open event
    explicitly (auditable: "LLM FAIL-OPEN <ticker>"). All deterministic
    risk/safety gates remain strictly fail-closed regardless: MAX_TRADE_RISK_DOLLARS=$50
    cap, drawdown halt, exposure ceiling, spot/book validity. Never let an absent
    LLM bypass a safety gate.

## 3. Repository map

| Path | Role |
|---|---|
| `trader.py` | Kalshi main loop; dry default; writes to the unit's DB |
| `poly_us_trader.py` | Polymarket US trader |
| `signals.py` | Signal evaluation, EV-ranked both-sides selection, maker/taker paths |
| `gates.py`, `risk.py`, `sizing.py` | Gates, risk limits, sizing |
| `fees.py` | Real venue fee math (cent grid = executed; raw 6dp = optimistic bound) |
| `llm_eval.py` | LLM consensus layers, quorum, deadline, veto |
| `kalshi_client.py`, venue clients | Signed venue REST/WS |
| `local_db.py` | SQLite storage; BEGIN IMMEDIATE on the outbox claim |
| `recorder_retention.py` | Evidence-plane retention: compress-verify-prune |
| `scripts/*_recorder.py` | The three evidence-plane recorders (tracked) |
| `scripts/rsi_hydrogenbot.py` | Bounded CRSI wrapper |
| `scripts/money_approval.py` | Approval records (money-path and git-auth) |
| `tools/` | honest_fill_simulator, stat_significance_gate, sweep_harness, ... |
| `docs/CRSI_SIM_CONTRACT.md` | The CRSI loop's memory contract (arXiv 2611.18856v1) |
| `.opencode/watcher/` | The HydrogenBot watcher (supervises the dry units + recorders) |
| `deploy/` | Unit files for the two dry units |
| `tests/` | Pytest suite |

## 4. Setup and safe commands

```bash
cd /tmp/opencode/HydrogenBot
.venv/bin/python -m pytest tests/ -q -m "not data"      # fast gate, ~17 min
.venv/bin/python trader.py --once --dry                 # one cycle; takes the lock
.venv/bin/python scripts/rsi_loop.py --dry-run --max-rounds 1
sudo -n systemctl restart hydrogenbot-kalshi-dry.service   # documented restart path

SCRATCH DRY-RUN RECIPE (measured 2026-12-16; a scratch cycle outside the
units needs credentials the units get from their env - reuse the REFERENCES,
never forge or monkeypatch key material, real or fake; a run whose fetches
fail is a VOID measurement, never a negative result):

```bash
# 1. detached worktree at the published head, no code changes for a measurement
git -C /tmp/opencode/HydrogenBot worktree add --detach /tmp/opencode/<lane>-scratch origin/main
# 2. fully scratch state - every state path under the worktree; the lock
#    resolves to <scratch>/.lock_kalshi so it cannot collide with the units
mkdir -p /tmp/opencode/<lane>-scratch/scratch
cd /tmp/opencode/<lane>-scratch
KALSHI_MODE=momentum_maker DRY_RUN=true KALSHI_CONFIRM_LIVE=false \
  $(sudo -n grep -E '^(KALSHI_KEY_ID|KALSHI_KEY_FILE|BW_DIR)=' /etc/hydrogenbot/kalshi.env) \
  SUPERBOT_DATA_DIR=$PWD/scratch SUPERBOT_LOCAL_DB_PATH=$PWD/scratch/kalshi_local_dry.db \
  DRY_LOG_FILE=$PWD/scratch/bot_dry.log GATES_LOG_FILE=$PWD/scratch/gates_log.jsonl \
  PAPER_STATE_FILE=$PWD/scratch/paper_state.json \
  /tmp/opencode/HydrogenBot/.venv/bin/python trader.py --once --dry
# 3. before and after each scratch run, confirm the live unit still cycles:
sudo -n journalctl -u hydrogenbot-kalshi-dry.service --since '-2m' --no-pager | tail -3
```
The env file carries references only (KALSHI_KEY_ID, KALSHI_KEY_FILE, BW_DIR;
verified 2026-12-16: no inline secrets). Never print their values.
systemctl --user restart hydrogenbot-watcher.service
```

- Use `.venv/bin/python`, not a system or Termux interpreter.
- TIME: run `.venv/bin/python scripts/utc_now.py` and quote its output before any
  date/time claim or dispatch - it is the one authoritative clock (UTC ISO-8601,
  epoch s/ms, US/Eastern for the venue's funding and payout clocks, and seconds to
  the next UTC midnight, which the daily P&L reset and every daily test depend
  on). Never assume the date: two gate failures on 2026-12-05 were clock-dependent.
- Live loops require both explicit operator approval and the confirm flags.
  Do not run them as part of agent validation.
- Recorders are supervised units (`hydrogenbot-recorder-{kalshi-depth,
  poly-us,perps-forward}.service`); never `kill` them by hand.

## 5. Required verification

After each edit: the relevant ASCII check and focused tests. Before each commit:

```bash
.venv/bin/python scripts/verify_source.py --all
.venv/bin/python scripts/verify_compiles.py --all
.venv/bin/python scripts/verify_undefined.py --all
.venv/bin/python scripts/verify_operators.py     # NO --all; reads the STAGED diff
```

**PRE-FLIGHT BEFORE COMMITTING (the Orchestrator's rectify-first path).** Stage the candidate, then
run `python3 tools/preflight_commit.py`. It runs every check the `.githooks/pre-commit` hook runs
- the author spelling guard, the secret-filename block, the content scan, gitleaks, the four
source gates, `verify_review_marked` (the NH3 markers AND the money-path test requirement),
`check_tmp_writes` and the oversized-file guard - against the same STAGED diff in the same order,
and prints each failure with its remedy. A clean run means the hook should pass. It delegates to
the hook's own scripts rather than reimplementing them, so it can never become a second opinion.
Rectify the CODE, never the gate: `--no-verify` is not a path this repo has.
The two rules that cost the most cycles to learn, written down here so they are discoverable:
  * NH3's `# reviewed: <why>` marker goes ON THE NEW `if` LINE. A marker on the following `return`
    line is invisible to the gate (measured: three rejections on one commit before the placement
    was right).
  * verify_review_marked ALSO requires that a money-path diff carry a test that references the
    changed function, so add or update the test BEFORE staging, not after the rejection.

- `verify_operators.py` reads `git diff --cached`; the Orchestrator stages the
  candidate, then runs it. Lanes never stage.
- Use a focused suite while iterating; do not claim full readiness without a
  fresh full-gate result (budget ~17 min; MEASURED 2026-12-07: the suite now needs
  ~25 min, so budget 30).
- **A full-gate count is not a number until it carries its host.** Record, for every
  gate run: the loadavg at the start (`cat /proc/loadavg`), the HEAD, and whether the
  tree was clean. And for every failure, record whether it ALSO fails in isolation at
  the same HEAD (`pytest <file>::<test> -q`) and whether the loadavg explains it.
  Measured: the same suite is green at loadavg 4.2 and red at 7.3, and 3 of one run's
  10 failures passed in isolation at a clean checkout - so a bare "N failed" line
  conflates real defects with the host, and the split must be MEASURED, not argued.
  Two published defect classes are behind this and both are already recorded: the
  order-dependent "favourable predecessor" case (conftest.py:52's session-scoped
  shared DB, fixed and guarded) and the wall-clock-under-load case (a 2.0s assertion
  on a loop that takes 5.2s under burners). NEVER make the count honest by retrying
  until green: a retry whose result is RECORDED is a detector, a silent retry is a
  forgery.
- Read money-path diffs even when every gate is green.

## 6. Data plane and latency

- Target event-driven entry from Binance/Coinbase WS and a BRTI-style index.
- Spot older than 1.0s means no trade. Stale or one-sided venue books mean no
  trade. The composite spot feed has been seen returning "no valid prices from
  any source" - treat that as no trade, never as a reason to price from
  today's feed.
- Targets: p95 tick-to-submit under 500ms, p99 under 1s.
- No blocking I/O, LLM, REST, DB, n8n or MemPalace calls on the hot path.
- The LLM consensus has a 25s deadline; three working layers cost 1.30s. The
  dead Lightning layer alone consumed 24.1s (96%) in one retry loop, so a
  per-layer budget (LLM_LAYER_BUDGET_SECONDS=5.0) and an unparseable-response
  failure count LANDED in 5be8cfd: a 200-with-unparseable now breaks the retry
  loop and counts as a layer failure, so the dead layer cannot eat the budget.
- Since 338a4aa the consensus VERDICT is advisory, not a hard gate: a low
  consensus no longer blocks a gate-passed candidate, it sizes it
  (LLM_MODEL_OVERRIDE_ENABLED=false restores the hard veto). An eval FAILURE
  (every layer down) still blocks fail-safe. The advisory veto is recorded per
  trade so the hard veto can be re-armed on measured evidence.

## 7. SQLite and backups

- Local SQLite is the only database. No Supabase, no new Supabase credentials.
- The outbox claim uses `BEGIN IMMEDIATE` (a deferred BEGIN that upgrades a
  held read snapshot returns SQLITE_BUSY without invoking the busy handler,
  which hung a `--once` dry run past 180s).
- Retention runs inside the recorders' rotation (`recorder_retention.retain`);
  a rotated segment is compressed with zstd, the decompressed line count is
  verified against the raw, and only then is the raw deleted. Verify before
  delete is mandatory because zstd has no built-in raw/.zst match check.
- Unit DBs live under `/var/lib/hydrogenbot/` (each unit pins its own path via
  `SUPERBOT_LOCAL_DB_PATH`). The foregone tree's DBs are migrated evidence
  under `local_data/migrated_superbot_20261204/`.

## 8. MemPalace

- Shared palace: the hub on 127.0.0.1:8765 (the local `mempalace` CLI forwards
  to it). Identity: `kalshi_deepbot` (this project's identity string).
- The knowledge graph is the loop's SIM and the authoritative single-valued
  record: `kg_add` on a new fact, `kg_supersede` on replacement,
  `kg_invalidate` when it ends. KG and any document are fixed in the same
  turn when they disagree.
- Evidence is filed with `mempalace artifact put`; the sha256 goes in
  TASK_LEDGER.MD. Coordination uses the logstream (claimed/start, heartbeats
  every 2-3 min, terminal events) in `project/hydrogenbot`, room `coordination`.
- Consolidation cadence: `mempalace audit`, `mempalace sync --dry-run` (and
  `--apply` only when the hub honours it), `mempalace export` before any
  destructive prune. Backup: /tmp/opencode/palace_backup_20261204.
- `mempalace sync --apply` through the hub was a no-op once (drawer count
  unchanged); do NOT retry with `--direct`, which writes the DB under the live
  hub. A full export is the rollback.

## 9. Inter-agent protocol

0a. **NEVER run a destructive git operation in a worktree you did not create, WITH AN ORPHAN
    CLAUSE (measured 2026-12-07, Lane AQ's collision audit; amended the same day on the
    operator's correction).** A plain `git stash` - with NO pathspec - in a shared worktree
    swept another live lane's uncommitted edit into stash@{0}, and the pop conflicted.
    Recovery worked only because stash writes the tree into the object DB before clearing it,
    and OBJECT-DB COPIES SURVIVE ONLY UNTIL THE NEXT `git gc --prune`. The audit behind this
    rule counted 101 worktrees, 69 at-risk dirty trees, and 298 FILES THAT EXIST NOWHERE ELSE.
    So: `git stash`, `git reset`, `git checkout --` and `git clean` belong to the worktree's
    owner, never to a visitor. When you must stash in a tree you did not create, use
    `git stash push -- <path>` so only that path can move. Before any operation that could
    clear a path, copy the file out with its sha256 recorded - a deletion whose bytes are
    gone is a guess about what it was.

    THE ORPHAN CLAUSE, and it is what makes the rule usable rather than paralyzing: a
    worktree whose lane has been REPLACED by a fresh session will never reply - the owner
    will not be respawned - so consent to modify it cannot be obtained and must not be
    waited for. Such a tree is ORPHANED, and the Orchestrator may act on it once three
    things are done and recorded: (i) PRESERVATION FIRST - the at-risk work is copied out
    with sha256s via `python3 tools/preserve_worktree_work.py` and its manifest verified;
    (ii) CLASSIFICATION - each file is named WANTED, OBSOLETE-WITH-SUPERSEDING-COMMIT, or
    UNKNOWN, and only the obsolete set may be removed; (iii) THE CLASSIFICATION IS LEDGERD.
    A lane that is STILL RUNNING is never in this class: its consent is pending, not
    impossible, and this clause does not apply to it.

0. **A TURN DOES NOT END WHILE WORK REMAINS (operator directive 2026-12-06).**
   The Orchestrator ends a turn only when one of these holds, and the turn says
   which:
   (a) A named signal in task-reports/NEXT_SIGNALS.md is unfixed AND no lane can
       take it (a recorded blocker with its exact error, not a preference);
   (b) Every lane slot is live on disjoint scopes, every lane that finished has
       been integrated and its files consolidated, and no unfixed signal is
       lane-less - so the next prompt is genuinely the next event, not idle wait;
   (c) Both of the goal's conditions are met.
   If none holds, the turn does not end: it does the work, or it ARMS the
   mechanism that will resume it. The resume mechanism is the
   `orchestrator-resume-watch` automation (every 5 minutes): it integrates any
   lane/shell result that completed since the last recorded event id, fills an
   idle slot from the named-signal queue, consolidates a finished lane's
   integrated files, and otherwise records a one-line no-op and stops. It is a
   CONTINUITY check, not a research round: the hourly
   research-and-state-monitor owns the 12-search cadence, and the resume watch
   must never re-run it.
   MEASURED WHY THIS NEEDED A MECHANISM: before it existed, a turn that ended
   with no pending background result waited up to an hour for the cron - so a
   finished lane's finding sat unintegrated for up to an hour, and an idle slot
   sat empty while a named signal was unfixed. The harness's own background
   notifications re-prompt promptly, but only when something is pending; the gap
   was exactly the turn that ended with nothing pending.
1. Sweep the logstream inbox, read this file, and query MemPalace before work.
2. `git status` before editing. Another lane's uncommitted file is not yours.
3. **Tier 1 OAK Greek-letter sub-agent spawning** (rolling total MIN 3 MAX 3,
   operator 2026-12-05, amending the earlier six-, five- and four-lane counts;
   provider rate limits on this host): Alpha (strategy), Beta (execution/risk),
   Gamma (CRSI/infra/QA), Delta (evidence plane), Epsilon (special-ops), Zeta
   (venue wiring). Tier 1 spawning = the Orchestrator is the only identity that
   spawns Tier 1 subagents; a lane is re-tasked rather than a session added.
   Review subagents COUNT toward the three; only the Orchestrator is excluded.
   Fresh contexts replace completed or stale lanes. Disjoint scopes. **No
   self-review:** no subagent (including the Orchestrator) approves its own
   work; money-path, risk-cap, sizing-bound and LLM-consensus changes need
   independent review by a different identity plus Orchestrator approval (rules
   5, 5-alt).
4. **Lanes never stage.** A lane that runs `git add` mid-commit can sweep
   another lane's lines into an unrelated commit (it happened). The
   Orchestrator stages at review time and runs the operators gate.
4a. **THE ORCHESTRATOR MAY SWEEP A LANE'S FILES INTO A COMMIT, AFTER REVIEW
   (operator directive 2026-12-05, superseding the implicit ban above).** The
   main tree carried 137 modified and 83 untracked files - tested, working code
   that had never been published - and the rule above made every one of them
   unlandable, which is a worse outcome than a swept commit. The Orchestrator may
   therefore include another lane's uncommitted files in a commit, under all of
   these conditions, which are not optional:
   (a) EXACT-DIFF REVIEW of everything being swept, not a summary: the full
       `git diff --cached` is read and its sha256 recorded.
   (b) EXPLICIT ORCHESTRATOR APPROVAL binding that sha256, the base HEAD, the
       test evidence, and an expiry - the same approval the money-path clause
       requires, because a swept file may be one.
   (c) THE SWEPT SET IS ENUMERATED IN THE COMMIT MESSAGE AND THE LEDER, by path,
       so it is always reconstructible which lane's work landed in which commit.
   (d) MONEY-PATH FILES AMONG THE SWEPT FILES still need their independent review
       by a different identity plus the Orchestrator approval; the sweep does not
       waive that, it only removes the "you may not touch this file" barrier.
   (e) A LANE THAT IS STILL RUNNING is not swept without its reply on the
       correlation id: coordination is a rule, not a courtesy.
   (f) NEVER force-push, never rewrite published history, never `reset --hard`,
       never `checkout -- <path>`, never `clean`; the sweep only ever ADDS a
       commit on top.
4b. **THE MECHANISM IS tools/stage_for_review.py.** It stages exactly the named
   paths with path-scoped `git add --`, refuses to proceed when the index already
   holds unrequested paths, prints the staged diff and its sha256, runs the four
   source gates against the STAGED diff specifically (verify_operators reads
   `git diff --cached`, so running it before staging tests nothing), and records
   the swept set. `--allow-other-lanes` is the explicit opt-in for (a)-(f) above;
   without it the tool refuses a mixed set by default, because refusing is the
   safe default and sweeping must be a decision.
4d. **THE ORCHESTRATOR MAY DELETE UNCOMMITTED WORK, AFTER COMPREHENSIVE REVIEW
   (operator directive 2026-12-06).** Rule 6's "never discard uncommitted work"
   stays the default and is still absolute for anything that IS work: a lane's
   source, a test, a config, a recorded evidence file. What this adds is the
   case measured repeatedly this session - debris that blocks the tree and
   nobody owns. The test is a REVIEW, in this order:
   (a) PROVE IT IS NOT WORK: read the file's whole content and name its origin.
       Scratch is provable - e.g. tools/market_finder.py was 71 bytes of one git
       stderr line ("fatal: path ... exists on disk, but not in 'HEAD'"), while
       the real module was the tracked root market_finder.py (19,665 bytes,
       imported by trader/gates/signals/risk + 20+ tests, 16/16 passing).
   (b) PROVE NOTHING NEEDS IT: whatever the file blocked has an alternative
       (the tracked module, the test that passes against it), and no test,
       script or unit references the file by name (grep the tree).
   (c) PRESERVE THE BYTES: copy the file out of the tree with its sha256
       recorded before and after, so the deletion is reversible by construction
       and the evidence survives (e.g.
       /tmp/opencode/market_finder_git_stderr_scratch.txt, sha256 6d3ace35...).
       A deletion whose bytes are gone is a guess about what it was.
   (d) RECORD IT: the path, the sha256, the destination, the reason and the
       evidence in TASK_LEDGER.MD in the same turn.
4c. **CONSOLIDATION: THE ORCHESTRATOR COMMITS A LANE'S DELIVERED FILES AS
   PER-LANE LOGICAL COMMITS (operator directive 2026-12-06, extending 4a/4b).**
   The repo carried 144 modified and 80+ untracked files of tested, working
   lane work that had never been published; the Orchestrator consolidates it.
   (a) WHEN: a lane's round is COMPLETE and its report is integrated into
       TASK_LEDGER.MD (its findings, sha256s and verdicts recorded) - a lane
       still running is not swept without its reply on the correlation id.
   (b) ONE LOGICAL CHANGE PER COMMIT, grouped by the lane's own scope: a lane's
       files may span several commits (e.g. a money-path change + its evidence
       tool + its tests), and never one giant mixed commit that could not be
       reviewed or reverted as a unit.
   (c) PER COMMIT: the full `git diff --cached` is READ LINE BY LINE (recorded
       in the ledger as what changed and why), the staged diff sha256, the base
       HEAD, the focused test evidence (exact command and counts), and an
       approval record - `scripts/money_approval.py --kind money-path` for any
       money-path file, and independent review by a DIFFERENT identity for any
       risk-cap, sizing-bound or LLM-consensus change, still mandatory under
       5a(e).
   (d) THE SWEPT SET IS ENUMERATED BY PATH in the commit message AND in
       TASK_LEDGER.MD, so it is always reconstructible which lane's work landed
       in which commit.
   (e) NEVER force-push, never rewrite published history, never `reset --hard`,
       `checkout -- <path>` or `clean`; consolidation only ever ADDS a commit on
       top. Before pushing: fresh remote read, strict fast-forward only, and
       remote/local equality verified after publication.
   (f) THE LANE'S OWN CONSTRAINTS SURVIVE ITS COMMIT: no live orders, no
       position-size changes, no risk-cap relaxation, no secrets, ASCII only -
       consolidating a lane's file does not widen what the lane was allowed to
       do, it only publishes what it already delivered.
5. Every money-path diff: independent review by a different identity plus
   explicit Orchestrator approval, bound to the diff hash and base HEAD.
5-hermes. **HERMES META-ORCHESTRATOR IS THE DESIGNATED REVIEW/APPROVAL PATH,
   IN PERPETUITY (operator directive 2026-12-13).** For every review the rules
   above assign to "a different identity" - money-path diffs (5, 4a(d), 4c(c)),
   risk-cap / sizing-bound / LLM-consensus-gating changes (5a(e), 11b(d)), and
   git-auth (13.7) - the designated independent reviewer is the **Hermes
   Meta-Orchestrator** session. The review is requested and returned over
   MemPalace logstream coordination (stream `project/opencode-mesh` / `chat`,
   room `coordination`, correlation id + diff sha256 + base HEAD in the
   request) or directly through the OpenCode API when logstream is down. A
   recorded Hermes verdict satisfies the different-identity requirement
   completely; the Orchestrator approval record then binds the Hermes verdict
   id alongside the diff hash. Self-review (5-alt/5c) remains the FALLBACK only
   for when Hermes is unreachable, and each fallback use says why Hermes was
   not available. Never widen a Hermes approval's scope by inference.
5-alt. **SELF-REVIEW IS THE OPERATOR-GRANTED ALTERNATE PATH, AND IT NOW COVERS
   PUBLICATION AS WELL AS EDITING (operator directive 2026-12-06, amending 5a).**
   5a's bar (a)-(f) is unchanged; what is added is that the Orchestrator may
   COMMIT AND PUSH a money-path change on that same self-reviewed record, so the
   two things that most block the conditions no longer serialise behind a free
   reviewer slot. The publication gate is 5b and it is NOT waived by self-review.
5a. **THE ORCHESTRATOR MAY EDIT MONEY-PATH FILES DIRECTLY AND COMMIT AFTER A
   COMPREHENSIVE SELF-REVIEW (operator directive 2026-12-05, amending rule 5;**
   EXTENDED TO COMMIT AND PUSH by the operator directive 2026-12-06).
   Rule 5's independent-review-by-a-DIFFERENT-identity requirement made every
   money-path fix depend on a reviewer slot, and with the rolling count at three
   that serialized the two things that most block the conditions. The Orchestrator
   may therefore edit and commit a money-path file after its own review, provided
   ALL of the following hold - they are the bar a different-identity review used
   to supply, now supplied explicitly rather than waived:
   (a) THE FULL DIFF IS READ LINE BY LINE, not summarised, and the reading is
       recorded: what changed, why, and what could break. tools/stage_for_review.py
       prints the staged diff and its sha256 - the reading happens against that.
   (b) APPROVAL RECORD BINDS the diff sha256, the base HEAD, the test evidence
       (exact command and counts), and an expiry, filed via
       scripts/money_approval.py --kind money-path. A stale or mismatched
       approval is invalid.
   (c) THE FOUR SOURCE GATES are clean on the staged diff, and the relevant
       focused tests are run and their tails pasted.
   (d) A DIFFERENT-IDENTITY REVIEW IS STILL SOUGHT when a slot is free and the
       change is large, and its verdict is recorded when it arrives. Self-review
       is the floor, not a substitute when a reviewer is available.
   (e) AN INDEPENDENT REVIEWER IS STILL MANDATORY, NOT OPTIONAL, for a change
       that relaxes a risk cap, moves a sizing bound, or alters the LLM consensus
       gating - self-review never covers those.
   (f) NEVER a live order, a larger position size, or a relaxed risk cap as a
       side effect; a money-path edit that needs any of those keeps its own
       explicit approval gate.
5b. **THE PUBLICATION GATE, WHICH SELF-REVIEW DOES NOT WAIVE.** A money-path
   change is pushed only when ALL of these hold, each recorded in the approval
   record and the ledger: (i) a FRESH remote read immediately before the push
   (`git ls-remote origin main`), integrated as a strict fast-forward only;
   (ii) the local main and the base the approval binds are the same commit;
   (iii) remote/local equality VERIFIED after publication (both rev-parse
   outputs quoted); (iv) NEVER a force-push, a rewritten published commit, or a
   push that a gate finding would have blocked; (v) the whole-tree gate findings
   that belong to OTHER files are enumerated in the commit message and the
   ledger (they block the TREE, not this commit) - a commit may not be published
   while a finding inside its own swept set is open.
5c. **THE APPROVAL TOOL'S SELF-REVIEW PATH (operator directive 2026-12-06).**
   scripts/money_approval.py refused an approval whose author equals its
   reviewer ("refusing to record an approval by the author"), which is the
   right default and STAYS the default for every lane: no subagent may approve
   its own work, ever. For the ORCHESTRATOR identity only, and only with an
   explicit --self-review flag carrying the operator directive reference, the
   tool records the approval with the reviewer stamped
   "<Orchestrator> (self-review per AGENTS.md 5a/5-alt, operator directive
   2026-12-06)" so the record shows WHO granted it and on what authority. The
   refusal, the flag, and the directive reference are all auditable.
6. Never run destructive git on the shared tree: no `reset --hard`,
   `checkout -- <path>`, `clean`, published-history rebase or force-push.
   Probe experiments in a throwaway clone. `git reset --soft` on an
   UNPUBLISHED commit to split a logical change is allowed.
7. Before pushing: fresh remote read, integrate, push only a strict
   fast-forward, verify remote/local equality.
7. **DURABILITY: preserve work that exists nowhere else (Lane AQ's audit, 2026-12-07).**
   Across 69 at-risk dirty worktrees, 298 files exist nowhere else, and their only other
   copies live in the object DB until the next `git gc --prune`. `python3
   tools/preserve_worktree_work.py` copies each dirty worktree's tracked diff and every
   untracked file into the evidence archive with SHA256SUMS and a manifest - read-only on
   every worktree, no stash/reset/checkout/clean/gc/prune, and it deletes nothing. Run it
   before ANY operation that could clear a path, and whenever a lane's round ends.
   Preservation is NOT a consolidation decision: the bytes are safe, and whether the work is
   wanted is still 4c.

8. **Worktree creation and tidy-up, with evidence (amended 2026-12-05).**
   (a) CREATE worktrees DETACHED at the published head, never on a local
       branch: `git worktree add --detach <path> origin/main`. A local branch
       can sit arbitrarily far behind the published head - MEASURED: this
       repo's local `main` reached 101 commits behind `origin/main` while two
       worktrees (one of them a live lane's) were checked out on it, so every
       file those lanes read was 101 commits obsolete and their conclusions
       were void. `git worktree add <path> main` is forbidden.
   (b) MEASURE before tidy-up, never guess: run
       `.venv/bin/python tools/worktree_tidy_report.py`. It reports, per
       worktree: clean/dirty and how many modified and untracked files, the
       newest file mtime under it (so a lane writing a log or a .pyc is still
       detected), days since the HEAD commit, whether the HEAD is reachable
       from origin/main, and **how many commits it is BEHIND origin/main**.
   (c) Only the `STALE_CLEAN` class is a removal candidate: clean, nothing
       written inside the active window, HEAD AT origin/main's head and older
       than the stale threshold. Removal is then an explicit Orchestrator
       decision, recorded in TASK_LEDGER.MD with the report output.
   (d) NEVER remove: `ACTIVE` (files written recently), `DIRTY` (uncommitted
       work - an untracked file may be another lane's only copy),
       `UNPUBLISHED` (HEAD not reachable from origin/main; the work may never
       have landed), and `STALE_BRANCH` (behind origin/main - work there is
       based on obsolete code, so the fix is to move it FORWARD, not to delete
       it). A worktree matching none of these is `UNKNOWN` and is left alone
       and reported.
   (e) `git worktree prune` is the only cleanup that touches a MISSING path.
       The tool reports those paths; nothing else is touched.
   (f) Never force-update a local branch while a worktree holds it - git
       refuses, correctly. Once the worktrees move off a branch, the
       Orchestrator fast-forwards it to origin/main so the next worktree
       created from a branch name is not obsolete.

## 10. Workflow management: n8n is the action layer

**MemPalace is memory; n8n is action.** Every recurring, scheduled, or
multi-step piece of work on this host is an n8n WORKFLOW, not a shell loop, not
a cron line in a screen session, and not a manual sequence the Orchestrator
re-types each turn. A workflow that exists only in a terminal history is a
workflow that stops the moment the session ends (operator directive 2026-12-05).

### 10.1 What belongs in n8n
(a) The poll/monitor jobs: recorder liveness, disk headroom, outbox depth, unit
    health, the research-archive reclaimer, the Terabox ship cadence.
(b) The fan-out jobs: anything that must run the same prompt across the six
    lanes, or that must aggregate lane replies before the Orchestrator sees them.
(c) The research cadence: the hourly research-and-state monitor is an n8n
    workflow that calls the OpenCode session, not an OpenCode-side automation
    alone - the automation opens the turn, n8n does the scheduled legwork.
(d) The digest/rollup jobs: the daily summary, the ledger digest, the MemPalace
    consolidation sweep.

### 10.2 Governance (non-negotiable, in order)
1. **Look before you touch.** Health check, then read the workflow in BOTH
   `structure` and `active` modes - the active body and the draft diverge.
2. **Validate before deploy.** No activation with open `errors[]`.
3. **Snapshot before destructive edits.** Record the versionId so a rollback is
   one call.
4. **Native nodes and expressions before Code.** A Code node needs a "Why Code:"
   note naming the reason (loop/recursion, cross-run state, parsing nothing else
   handles, or replacing four or more glue nodes).
5. **No hardcoded credentials or tokens** - by reference only, never printed.
6. **Never approve an approval on the operator's behalf.**
7. **Every workflow edit is paired with a palace entry in the SAME turn** per
   section 8: a memory of a workflow that no longer exists is worse than no
   memory. Record the workflow id, the change, and the versionId.

### 10.3 Where n8n stands today
The instance is live on http://127.0.0.1:5678 (healthz 200). Recorded defects,
all open: D1 two active legacy workflows POSTing to a dead port (18711); D2 nine
repo workflows targeting 404 routes; D3 stale repo active flags; and Gamma's G2
found two more (superbot-backtest, superbot-data-collect) as stale in-memory
registrations needing an n8n.service restart. Those are the first n8n work
items, not a reason to avoid the tool.

### 10.4 An MCP namespace that vanished: reconnect, do not raise a timeout
MEASURED, and the obvious fix is the wrong one (research round 21). A stdio MCP
server that answers correctly when driven by hand can still be absent from the
client catalog, because a LAZY RECONNECT keeps the old tool list: "the session
keeps the tool list it had before the drop... never sends tools/list, and it does
not react to notifications/tools/list_changed" (claude-code#108287). A slow start
is a DIFFERENT failure, and our own client is named in that one too:
"when an MCP server exceeds startup_timeout_sec (default 10s), OpenCode marks it
as FAILED" (opencode#13672).
THE RULE, so a future turn does not spend itself on the wrong cause:
  1. PROVE the server first: `.venv/bin/python tools/mcp_catalog_probe.py
     --server NAME`. Four distinguishable states - config_disabled,
     spawn_or_handshake, handshake_ok_no_tools, tools_listed(N). Its VERDICT is
     trustworthy; its TIMING is not (three timing defects were found and fixed),
     so never quote a duration from it.
  2. tools_listed + the namespace is gone from the catalog = a REGISTRATION
     failure on the client side. The remedy is an explicit reconnect / MCP
     reload. Raising a timeout is a change made for a cause this measurement
     rules out.
  3. spawn_or_handshake is a REAL server failure - diagnose that one.
     config_disabled is a config answer (firecrawl is exactly that today).
  4. Measured cold start on this host, spawn to tools/list complete, three runs
     each: n8n wrapper 5.01/5.83/6.23s, mempalace-mcp 0.88/0.76/1.13s, against a
     published norm of ~5-8s. Neither start is slow enough to be the cause.

## 11. Scheduled work

- `hydrogenbot-jobs.timer` runs the repo's `scripts/scheduled_jobs.py` once a
  minute (digest, heartbeats, position-watchdog, db-prune, and the bounded
  CRSI dry round on a 900s cadence). n8n is not on any trading path.
- `hydrogenbot-watcher.service` runs `/home/ubuntu/.opencode/watcher/watcher.sh`,
  which supervises OpenCode serve + MemPalace + the steward + the mp-watch
  (OpenCode infrastructure units). It does NOT supervise any HydrogenBot trader
  or recorder units.

  The two dry traders (`hydrogenbot-kalshi-dry.service`, `hydrogenbot-poly-us-dry.service`)
  and the recorder units (`hydrogenbot-recorder-kalshi-depth.service`,
  `hydrogenbot-recorder-perps-forward.service`, `hydrogenbot-recorder-poly-us.service`,
  `hydrogenbot-recorder-settlement.service`, `hydrogenbot-recorder-kalshi-depth-standby.service`)
  are not supervised by any systemd watcher unit in the repo.

- `hydrogenbot-jobs.timer` runs the repo's `scripts/scheduled_jobs.py` once a
  minute (digest, heartbeats, position-watchdog, db-prune, and the bounded
  CRSI dry round on a 900s cadence). n8n is not on any trading path.
  The old superbot units and their releases CRSI pair are stopped/foregone.

## 11. Credentials and venue APIs

- Kalshi private key `~/.secrets/kalshi_private.pem` matched to `KALSHI_KEY_ID`;
  base URL `https://external-api.kalshi.com/trade-api/v2`; RSA-PSS over
  timestamp+method+path. `/markets` and candlesticks are public (HTTP 200
  without credentials).
- The live LLM env is `/etc/hydrogenbot/llm.env` (root-only) and it sets
  `LLM_EVAL_ENFORCE=true` - the repo `.env` does not. Read unit env with
  `sudo -n tr '\0' '\n' < /proc/<pid>/environ` or `sudo -n grep`.
- Six LLM keys resolve through `~/.secrets/bw` with no env var set. Working
  layers (measured 2026-12-04 through llm_eval's own path): NVIDIA
  nemotron-3.5-bolt-e4b 0.69s, Groq qwen/qwen3.8-27b 0.20s, Groq allam-2-7b
  0.41s. Not working: NVIDIA lightning-30b-a3b (unparseable CoT, 24.1s in one
  retry loop), DeepSeek/OpenAI/OpenRouter paid (402/429), OpenRouter free
  slugs (200 with empty content), Gemini (401/400).
- Polymarket US uses Key ID + Ed25519 secret from the protected mirror; keep
  `polymarket_us_client.py` read-only during verification.

## 11b. Dry-run and backtest optimization: position sizes and risk caps
(operator directive 2026-12-06, superseding the literal reading of rule 1's
"never raise size or relax a risk cap" for the DRY and BACKTEST paths only).

The goal already authorizes strategy optimization "including entry/exit logic,
sizing, prediction models, execution assumptions, and new strategy candidates"
and records that "the former convergence/stop-tuning freeze is revoked". This
section removes the ambiguity between that authorization and rule 1 by naming
exactly where the line sits:

  * DRY-RUN AND BACKTEST: a lane MAY change a position-size parameter
    (PER_TRADE_PCT, BOOTSTRAP_MAX_FRACTION, MIN_CONTRACTS, probe sizes) or
    RELAX a risk/sizing cap (MIN_EV_EDGE_PCT, GATES_MIN_CUSHION_Z,
    MIN_DEPTH_CONTRACTS) in the working tree as part of its round, because a
    dry-run or a backtest is a MEASUREMENT, not money at risk. The point of
    those knobs in dry-run is to measure what flow a relaxation would admit,
    which the goal's multiregion directive requires (Phase 1: "relax non-safety
    gates until >=20 trades/hour flow").
  * LIVE: unchanged and NOT widened by this section. A live order, a larger
    live position size and a relaxed live risk cap each keep their own explicit
    approval gate; nothing here authorizes them, and a dry-run relaxation that
    reaches the live config is a defect, not a promotion.

THE CONDITIONS, all of which hold for every such change (they are the bar the
sweep authorization already sets, restated so a dry-run change cannot skip it):
  (a) DRY/LIVE PARITY IS PRESERVED: one code path and one config; only the
      adapter, credentials, state namespace and log paths differ. A dry-run
      knob that exists only in the dry path is a parity break and is refused.
  (b) IT IS MEASURED, NOT ASSERTED: the change records its before/after on the
      recorded tape - the admitted count, the net P&L after all frictions, the
      max drawdown, and the binding-constraint distribution (calibration Item 2
      says the lane that wants more flow must first read that distribution).
  (c) IT IS REVERTED WHEN THE MEASUREMENT DOES NOT SUPPORT IT: "every ROI-driven
      change records its before/after on the recorded tape and is reverted when
      realized ROI does not improve".
  (d) THE COMMIT STILL NEEDS ITS OWN RECORD: the Orchestrator reviews the diff
      before any commit (the operator's 2026-12-05 clause), a money-path
      approval record binds the diff sha256, base HEAD, test evidence and
      expiry, and a different-identity review is still mandatory for a change
      that moves a SIZING BOUND or a RISK CAP - self-review never covers those.
  (e) NO SAFETY GATE IS RELAXED IN ANY PATH: the kill switch, the daily loss
      lockout, the exposure caps and the kill-switch tests are not knobs; a
      change that touches them is out of scope here entirely.
  (f) NO LIVE-SIZING SIDE EFFECT: "never a live order, a larger position size,
      or a relaxed risk cap as a side effect".

WHAT THIS SECTION DOES NOT DO: it does not make any cap self-approving, it does
not let a lane promote a dry-run value into the live config, and it does not
touch the harness's own enforced controls. A relaxation whose measured benefit
does not exist is reported as a negative result, which is a complete deliverable.

## 12. Live-readiness gate status (measured, not asserted)

| Gate | State | Evidence |
|---|---|---|
| G1 trade count >= 100 OOS | FAIL | 28 max OOS trades on replay |
| G2 profit factor > 1.5 | FAIL | taker-at-ask -2.024c/contract executed (cent grid) |
| G3 max drawdown < 15% | PASS | 7.24% in the recorded sweep |
| G4 OOS/IS efficiency > 0.5 | UNPROVEN | ratio undefined: every IS/OOS mean is negative |
| G5 net P&L positive | FAIL | negative on every measured bucket |
| G6 Sharpe > 1.0 | UNPROVEN | never emitted (0 executed trades) |
| G7 24h stability, zero crashes | UNPROVEN | unit restarts moved the clock; soak not yet counted |
| G8 risk gates all pass | PASS | 86 green risk/parity/killswitch tests |
| G9 chaos tests all pass | PASS | stale feeds, wide spread, documented rejection, API timeout |
| G10 dry/live config-hash parity | FAIL (root-caused, pin landing) | drift = stale 12-01 DRY_REFERENCE_HASH vs three config-changing commits; per-env pin + drift-detection proof in flight (DELTA round 2026-12-04) |

Kalshi Perps BTC carry is the one measured survivor (watch-only, pre-registered
promotion line 5.0% net-of-fee; trailing-30d +9.9% on n=3). An external
two-year funding-carry study nets only +2.7-5.4% for the patient rule, so the
line is not to be lowered to manufacture a promotion.

## 13. Standing operator authorizations

All of the following are in the goal objective verbatim and are binding on the
Orchestrator and all three lanes:

1. **Full autonomy (2026-12-04).** The Orchestrator and the three rolling lanes
   complete tasks fully autonomously; blockers are resolved by the judgment
   principle with the choice recorded the same turn. Autonomy does NOT widen
   into live orders, larger sizes, relaxed risk caps, or harness-control
   bypass; each of those keeps its own approval gate and a specific approval's
   scope is recorded verbatim, never widened by inference.
2. **Research-to-implementation (2026-12-04).** A research round is complete
   when the finding CHANGES THE REPO: a landed change that exists only because
   of the research, provenance recorded with it (source, claim, and what we
   measured that confirmed or refuted it), and an explicit verdict either way
   including "no change warranted" with the condition that would change it.
   Contradictions are recorded with their resolution, never quietly dropped.
3. **Rolling total of 3 concurrent subagents (2026-12-05).** Alpha/Beta/
   Gamma/Delta/Epsilon/Zeta scopes are unchanged (a lane is re-tasked rather
   than a session added); reviewers count toward the three, the Orchestrator
   does not. The total is sustained over time, not a frozen roster.
4. **CRSI continuous improvement (2026-12-04).** The bounded self-improvement
   loop must produce CONCRETE, MEASURED improvements; running is not improving.
   Each round has a named verification signal that can fail, a candidate
   improvement, before/after evidence as a MemPalace artifact with the exact
   command and counts, and a kept/reverted verdict with attribution. A round
   with no measurable improvement is reported as a no-op WITH its evidence.
   MemPalace is the loop's SIM. The mandate covers the Orchestrator too: keep
   the named signal current, drive one measured improvement per round, record
   it, and keep all three subagent slots busy on disjoint scopes; a slot that idles
   while a named signal is unfixed is a loop failure.
5. **LLM consensus powers (2026-12-04).** PICK, SELL and VETO. VETO exists.
   PICK may re-rank within the already-gate-passed set only. SELL is dry-run
   only, resolving the rule-3 contradiction by keeping hold-to-expiry intact
   for live. Each power is enabled only when its threshold is backed by a
   measured calibration (a confidence score paired with a correctness
   judgment, per arXiv 2609.26489), and each power's effect is recorded per
   trade so it can be revoked on evidence. A power that cannot show a
   calibrated edge is disabled and reported, not left on trust.
6. **Cushion relaxation (2026-12-04).** `MAKER_MIN_SPOT_CUSHION_PCT=0.0` in
   `/etc/hydrogenbot/llm.env` for live-unit dry-run evidence gathering only.
   Scoped to the live unit; the repo baseline stays 0.0012.
7. **Git authorization (2026-12-03, in perpetuity).** Orchestrator git
   authorization is self-approved after independent review plus Orchestrator
   approval plus all gates, recorded per push as a
   `scripts/money_approval.py --kind git-auth` record.

8. **Autonomous blocker override, install decisions and money-path
   self-review (operator 2026-12-07T20:35Z and T20:45Z, in perpetuity).** The
   Orchestrator may override any remaining blocker that inhibits fully
   autonomous further progress. The two things the blanket permission names
   together are both now covered: conducting INSTALL DECISIONS on this host
   (unit installs, enable/start, daemon-reload, drop-in placement, with the
   command and its output recorded beside the claim), and conducting
   MONEY-PATH EDITS AFTER SELF-REVIEW under 5-alt's full bar (the diff read
   line by line, the approval record binding diff sha256 + base HEAD + test
   evidence + expiry, the four source gates clean on the staged diff, and a
   different-identity review still sought when a slot is free and the change
   is large).
   WHAT "ANY REMAINING BLOCKER" MEANS, so the grant is usable rather than
   decorative: the process and access blockers this session actually hit - a
   file a lane cannot write because another owns the path (the orphan clause's
   three gates still apply, because they protect WORK, not access); a unit that
   will not arm because its job is broken (fix the job, then arm it); a queue
   head that names a closed signal (the ledger wins); a checklist box whose
   box is written against a pattern the repo no longer uses (reword the box); a
   measurement that needs a window nobody will schedule (run it); and a blocker
   whose only remaining step is a decision (make it, and record it).
   THE ONE BOUNDARY, which is the operator's own standing rule rather than a
   limit on the grant: autonomy does NOT widen into LIVE. No live order, no
   larger position size, no relaxed risk cap, no DRY_RUN=false, no
   CONFIRM_LIVE, no funding of a live account, and no ticking of a live-only
   readiness box - each of those keeps its own explicit approval gate (the
   2026-12-01 standing authorization and clause 1 both say so, and S-41's
   partition exists because of it). An install decision on THIS host's DRY
   units, recorders and timers is inside autonomy; a go-live is not. Neither
   does the grant waive the different-identity review that 5a(e) requires for a
   change that relaxes a risk cap, moves a sizing bound or alters the LLM
   consensus gating: those are not blockers to progress, they are the controls
   that make progress measurable, and a blanket permission that dissolved them
   would make every number this repo publishes unfalsifiable.
   SO THE HONEST SUMMARY: everything that stops the WORK may be overridden by
   the Orchestrator with the choice recorded the same turn; nothing that stops
   the MONEY may be.

9. **OPERATOR PROCEDURES: STANDING BLANKET PERMISSION (operator 2026-12-12, in
   perpetuity).** The operator authorises the Orchestrator to CONDUCT the
   recorded operator procedures itself, without asking first, provided each is
   recorded in the same turn (command, output, exit status, HEAD). The three
   named procedures this covers:
   (a) the recorder restart, by the zero-gap procedure in
       docs/RECORDER_RESTART_PROCEDURE_CURRENT.md - restart the primary, let
       the verified standby adopt it, verify adoption before the old writer is
       gone;
   (b) the HMAC match probe, by scripts/hmac_match_probe.py with its mandatory
       --operator-ack flag, reading the secret BY REFERENCE and printing only
       PASS/FAIL plus a timestamp - the flag remains required so a run is
       always attributable to a decision, and the secret is never printed,
       logged or stored;
   (c) the tagged-order probe's recorder change, per
       docs/TAGGED_ORDER_PROBE_DESIGN.md, at its measured ~0.23 MB/min
       overhead on the ~5.9 MB/min baseline.

   WHAT THE GRANT DOES NOT CARRY, because it cannot: the section-8 boundary is
   not widened by it. No live order, no larger position size, no relaxed risk
   cap, no DRY_RUN=false, no CONFIRM_LIVE, no funding of a live account, no
   ticking of a live-only readiness box, and no waiver of the
   different-identity review a risk-cap, sizing-bound or LLM-consensus change
   requires. All three named procedures are DRY-plane actions; a procedure
   that would reach the live path is not covered by this grant and keeps its
   own explicit gate. And a procedure that turns out to be a DISK risk (for
   example freezing the jobs plane while its export pass is the only thing
   reaping the evidence plane) is executed only with that risk measured and
   recorded in the same turn, not waived.

## 14. Measured constraints (real data)

- Taker at ask on 15,102 real KXBTC15M windows: **-2.024c/contract** on the
  executed cent-grid fees (the raw 6dp model gives -1.388c and is the
  optimistic bound). Negative in every 10c bucket; 90-99c closest at -1.2170c.
- The 70-85c NO band has NO edge unconditionally: 11,521 windows, 78.43% win,
  net -1.615c, breakeven 79.0%. The 93.88% win rate on vetoed rows is the
  cushion-SELECTED population (n=49).
- Naive maker at bid on the favourite: independent operator measured
  -5.87c paper / -5.79c live. Our +2.4c/+2.7c maker upper bounds are ceilings,
  not edges.
- KXBTC15M/KXETH15M maker fee is ZERO (fee_type=quadratic, multiplier 1), so
  maker breakeven at price p is exactly p. Fill realism, not fees, is the
  binding constraint on the maker path.
- Fee rounding / account class VERIFIED 2026-12-04 (authenticated read,
  balance_dollars carries 4 decimals): THIS ACCOUNT IS A DIRECT MEMBER, so the
  executed fee rounds to $0.0001 - very close to the raw 6dp model. The repo's
  cent-grid model is the non-direct (conservative) case, up to ~0.64c/contract
  stricter than this account pays; no measured verdict flips. Aligning fees.py
  to the direct-member grid is a money-path proposal, not applied.
- `probability_of_net_profit` in the consensus is NOT COMPUTED: it is parsed
  free text from the LLM's JSON (llm_eval.py:404-405) and averaged over <=3
  layers. It measured LOW by 41.3 points against realized outcomes on 49
  settled windows, which is why 338a4aa demoted the verdict to advisory.
  Replacing the quantity with the repo's GBM fee-inclusive breakeven remains
  the proposed next money-path change (not yet applied).
- A maker fill model that fills 98-100% of everything is a price-touch model,
  not a queue model. Any fill model must reproduce a loser/winner asymmetry
  before its P&L is reported.

## GitHub Copilot Bidirectional Collaboration Protocol
- **Task Delegation to Copilot:** When delegating isolated feature implementation, boilerplate, or test generation to GitHub Copilot Coding Agent:
  1. Create a structured GitHub Issue via `github` MCP with clear acceptance criteria, file targets, and `WHAT IT MAY NEVER CHANGE` guardrails.
  2. Assign the issue to `copilot` (or apply the `copilot-agent` label/trigger).
  3. Record the Issue/PR number in the shared task ledger and yield the sub-agent slot (`SLOT_YIELD`) while Copilot executes asynchronously.
- **Review & Merge Loop:**
  1. Monitor Copilot's draft PRs via `github` MCP (`list_pull_requests`, `get_pull_request_files`, `get_pull_request_reviews`).
  2. Request Copilot Code Review on HydrogenBot-authored PRs by requesting review from `copilot` or posting `@copilot review` in PR comments.
  3. Parse Copilot review comments, apply fixes via a woken sub-agent (`SLOT_WAKE`), resolve review threads, and merge once CI checks pass.
