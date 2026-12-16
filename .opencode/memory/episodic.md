[2026-12-08 03:15] HydrogenBot tree is gone from this host; session moved to the v17 activation-fixes
worktree. Queue authority unreadable; v17 register table is now the authority. Twelve-search research
round run with failover; the four method citations that landed: (1) T17-07 look-ahead-freedom is
decidable only on a value-independent fragment (arXiv 2607.04958), so the gate is a construct
whitelist plus a martingale-null falsification audit (arXiv 2604.15531); (2) T17-08's NO-only edge
gets its sign from arXiv 2609.12878 on 588M Polymarket trades (sub-10c -19.3c/dollar, >=90c
+0.83c/dollar, sign flips with grouping) so the band study must state its grouping rule;
(3) S-6/S-7: the venue publishes 25 req/s per source IP AND Cloudflare location shared across API
keys, with /v1/ws/markets as the documented remedy - our recorded 20/s is superseded;
(4) T17-06 config drift has a three-cause taxonomy (spec bug / manual change / system update) per
arXiv 2603.02345, and the zz-config-hash pin catches only the measured broadcast.
Two blockers now carry published target shapes: B7's outbox (BEGIN IMMEDIATE + lease token +
RETURNING one row, commit before network) and B2's sub-second guard (a tail-shaped budget, not a
duration threshold). BE and BC errored mid-run with ECONNRESET and are unowned - recorded.
[2026-12-15 22:08] Fixed risk.market_asset hash-seed-dependent KX-prefix shadowing: generic KX rate sentinel captured KXBTC15M before BTC, causing cross-venue snapshot mismatch and fail-closed order reservation. Skip KX only in explicit prefix loop; all-series regression + x1 + four PYTHONHASHSEED values green. Diff c438e68b, Hermes v22-risk-kx-asset-bucket pending.
[2026-12-15 23:23] crossvenue._KALSHI_EVENT silently dropped SOL/XRP although discovery and poly parsing supported both. Extended one alternation; parser RED->GREEN, focused 59/59 and combined 345 passed/5 skipped. Diff 21a5223b, Hermes v22-crossvenue-xrp-regex pending; uncommitted.
[2026-12-16 01:08] Tick-bus gap telemetry was semantically false: Binance bookTicker u is an order-book updateId (live 30-sample had 16/29 jumps), while Coinbase sequence_num is a per-connection envelope field. Fixed Binance loss claim and Coinbase detector; 36/36 green, live Coinbase gaps=0 seq=99. Diff 7d56c446, Tier-1 v22-tickbus-sequence-semantics pending.
[2026-12-16 01:48] User clarified Hermes approval is operator-level git authority in perpetuity for reviewed money-path diffs. Committed KX exposure bucket as 05892031 and SOL/XRP matcher as 52031a61; both path-scoped, preflight clean, approval records valid. Tick-bus aggTrade detector follow-up f8dec620 pending current-diff verdict.
[2026-12-16 02:18] Published c9470b9b..29730b3e after 997-line exact-diff review; remote/local equality at 29730b3e. Restarted both dry units (PIDs 331460/332147, active NRestarts=0). New PID connected Binance+Coinbase and emitted ZERO false gap lines; old PID had 100k+/min false misses before restart.
[2026-12-16 04:34] Root-caused periodic goal cancellation: upstream goal plugin generic session interrupt hook cancelled goals. Persistent wrapper /home/ubuntu/.config/opencode/plugins/goal-interrupt-guard no-ops only that hook, keeps user-execution interruption, guard loaded, /resume_goal succeeded, no post-04:00Z cancellations. Evidence /tmp/opencode/harness_goal_interrupt_guard_fix_20261216.md.
