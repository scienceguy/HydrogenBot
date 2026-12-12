# Research verdicts, 2026-12-12 (research-to-implementation, AGENTS.md 13.2)

Source rounds: the two tavily rounds appended to `docs/RESEARCH_ROUNDS.md`
(2026-12-10T20:05Z and 21:05Z, 10 queries each; the rounds' own commit is
9973dda). Lane DJ-strategy's report and its MemPalace artifacts
(art_20261212T024919, ...024926, ...024934, ...025057) are the provenance;
the Orchestrator integrated this record and did NOT independently re-run the
tape sweeps this wake - where a number matches the repo's own recorded value
(AGENTS.md section 14) it is marked as corroborated, not re-measured.

## The round-level verdict: NO CHANGE WARRANTED for all ten queries

The baseline that makes "no change" the honest answer rather than a lazy one:
`guard_tick` in `/var/lib/hydrogenbot/latency.db` measures p50=0.015ms,
p95=0.018ms, p99=0.035ms (n=13,849 rows, 4 days). A tuning whose typical
effect is 6-16% of a 0.015ms median moves it by 0.0009-0.0024ms, which is
below the recorder's own precision - so the latency-shaped queries cannot
change the repo on this evidence.

| # | Query (abbreviated) | Verdict | The condition that would change it |
|---|---|---|---|
| 1 | maker fill realism / LOB queue model | NO CHANGE (see T1 below) | an adverse-selection term driven by real recorded book state that reproduces fill-LOSER > fill-WINNER on real rows |
| 2 | prediction-market maker/taker fee comparison | NO CHANGE | fees.py already models Kalshi 0.07 x C x P x (1-P); a divergent published schedule for THIS account's tier |
| 3 | Kalshi taker fee formula | NO CHANGE | the recorded -2.024c executed / -1.388c raw-6dp pair disagrees with a fresh tape sweep |
| 4 | Kalshi 15m liquidity rewards | NO CHANGE | a measured reward rate on a series we actually trade |
| 5 | Polymarket US fee schedule | NO CHANGE | volume-tiered rebates replaced the flat 0.0125 in Oct 2026; our tier's measured rebate |
| 6 | websockets asyncio TCP_NODELAY benchmark | NO CHANGE | a measurable tick-to-submit regression at our 0.015ms guard_tick median; 200ms-class effects are noise here |
| 7 | chrony NTP host tuning | NO CHANGE | a measured clock offset above the sub-ms guard_tick quanta on this host |
| 8 | asyncio uvloop / orjson throughput | NO CHANGE | 6-16% of 0.015ms is 0.0009-0.0024ms, below the recorder's precision |
| 9 | queue position short-term alpha | NO CHANGE | a recorded both-outcomes window wide enough to estimate the effect (today's is 5 ETH rows) |
| 10 | funding-rate carry | NO CHANGE | the external two-year study nets +2.7-5.4% for the patient rule; the pre-registered 5.0% promotion line is NOT to be lowered to manufacture a promotion |

## T1 - maker fill realism: the documented rejection

The honest fill simulator fills winners and losers at the SAME rate on the
only recorded window carrying both outcomes (ETH, band 70-85, tte_min=120,
5 rows): `fill_rate_winner == fill_rate_loser == 1.0`, asymmetry 0.0. On
BTC the asymmetry is `None` because only one outcome side is present.
AGENTS.md section 14 requires fill|LOSER > fill|WINNER at the same price
touch before any maker P&L is reported, so the model does not qualify.
Flip condition: an adverse-selection term driven by real recorded book
state, with a test on real rows showing the asymmetry reproduced. The
current 5-row both-outcome window cannot decide it, which is why this is a
rejection and not a manufactured term.

## T2 - probability_of_net_profit: measured, drafted, NOT landed

`llm_eval.py:404-405` parses this quantity as free text from the LLM's
JSON and averages it over <=3 layers; it measured LOW by 41.3 points
against realized outcomes on 49 settled windows. The proposed change is to
replace it with the repo's GBM fee-inclusive breakeven. THIS IS AN
LLM-CONSENSUS CHANGE, so AGENTS.md 5a(e) requires a different-identity
review plus Orchestrator approval before it lands. Status: measurement
recorded, patch filed as MemPalace artifact art_20261212T024926, no edit
to llm_eval.py. The 41.3-point figure matches the value recorded in
AGENTS.md section 14 (corroborated, not re-measured this wake).

## T3 - fee model: measured, drafted, NOT landed

Re-verified against the recorded tape: -2.024c/contract executed on the
cent grid over 15,102 real KXBTC15M windows, -1.388c on the raw 6dp model;
the rounding premium is ~0.63c/contract. THIS ACCOUNT IS A DIRECT MEMBER
(AGENTS.md section 14), so aligning fees.py to the direct-member grid would
move the executed figure toward the raw-6dp one. fees.py is money-path:
patch filed as MemPalace artifact art_20261212T024934, no edit made. The
-2.024c/-1.388c pair matches the repo's own record (corroborated, not
independently re-run this wake - a fresh full-tape sweep is the flip
condition for adopting the alignment).