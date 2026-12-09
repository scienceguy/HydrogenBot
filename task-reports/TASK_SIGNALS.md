Task Signals - named open signals (authority: task-reports/NEXT_SIGNALS.md queue + TASK_LEDGER.MD)

## Open, unfixed, no lane (top first as re-derived 2026-12-08T03:10Z)

1. zstd error 27 on a growing generation (BE errored mid-run, unowned). The mechanism is now
   documented: exit 27 is "Read error: Incomplete read", and the upstream issue that names it
   is precisely our case - the use case is "compressing log files while they're being appended
   (so the file size might increase during the compression)", and --no-content-size does not fix
   it. So the error is zstd refusing to compress a file that GROWS underneath it. It is the most
   likely cause of the promotion defect CA found (a standby twin appending to the same path),
   because a second writer on the same family makes the cold segment not cold. The proof that
   distinguishes the candidates is whether the error disappears when only one writer holds the
   lock. Candidates, weighted: (a) the standby twin, (b) the roll's rename/open ordering.
2. The n8n fix chain (BC errored mid-run, unowned): the ranked chain BD measured - R1 5CDrkWLv
   (6 dangling connections against 2 nodes, perfect 20-minute cadence, 5 of 5 errored); R2 the
   11 active cron workflows with zero executions ever; R3 firecrawl advertising 26 tools and
   402ing; the two stale in-memory registrations (superbot-backtest, superbot-data-collect,
   because non-webhook triggers live in ActiveWorkflowTriggers in memory).
3. B6's poly 404s from guesswork slugs (the fix is published and unstarted):
   poly_us_trader.py calls REST /v1/markets/<slug>/bbo and /book directly for
   guesswork-enumerated slugs while crossvenue.list_pm_slugs's 21 real slugs are NOT called by
   the trader. Route BBO/book calls through the harvest first and skip non-harvested slugs.
   The venue's documented remedy for repeated bbo/book calls is the /v1/ws/markets
   market-data subscription, so this also lands S-7.
4. B4's config-hash drift CONFIRMED and unresolved: the bridge unit's reference
   0832819076048050 against the actual d0ded23a36e42bef. kalshi-dry and poly-us-dry are
   unverifiable without a restart. The pin is deployed in
   deploy/dropins/hydrogenbot-job-bridge.service/zz-config-hash.conf.
5. B7's outbox blind spot (risk still open): n8n_client.py:218-223 treats "if not rows" as an
   empty queue after claim_pending_outbox_events can re-raise OutboxClaimError (local_db.py:1190).
   Target shape now published: BEGIN IMMEDIATE with a lease token, a RETURNING of one row, and a
   commit before any network call.
6. B5's funnel blocker is unrecorded: "Available markets: 9 | Tradable brackets: 0" over 86,673
   cycles with no per-filter rejection counts. Record per-filter counts so the top blocker is
   measurable.
7. B2/S-3's sub-second guard is unimodal: a duration threshold cannot separate short spikes from
   sustained periods; the answer is a tail-shaped budget, not a bimodal cut.
8. S-MF1: make the contract-granularity qty=0 floor loud at the measured $0.0226 cap (Beta's
   B1: $0.0018 x $12.55, not $0.18; highest price for at least one contract is 2.26c).
9. The consolidation backlog itself (39 dirty paths, per AGENTS.md 4c), with the 8 untracked
   test files preserved first.
10. Condition 2's open-item count from a fresh full fast gate.

## Closed (do not re-task)

S-5 (prune the poly ladder by assetPriceTerms BEFORE polling bbo), S-37, S-40, S-42, S-44,
S-46, S-51, S-26 (Kelly/min-EV gate calibrated), S-6 (refuted: per-IP was not the binding
constraint - and note the venue's real ceiling is 25 req/s per source IP AND Cloudflare
location, shared across API keys, which supersedes the recorded 20/s).