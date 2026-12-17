# Early-Zone Re-measurement on the post-restart tape (census #3 lever)

Lane: momentum · tape: hydrogenbot-kalshi-dry.service, since the 11:32:11Z restart
that picked up 64b24af (gate5 book-ts) + 55148a3 (logstream dedup) — 5.5h, 999
attributable `Signal PASS` lines. Read-only (journalctl/grep). No bound changed,
no code, no restart. Request: census #3 verdict (evt 13:49:44, quarantine
correlation) reopening the Early-zone review as the next timing lever.

## 1. Distribution, lines vs UNIQUE brackets

| class | lines | unique | line/unique dedup |
|---|---|---|---|
| **Early** | 252 | **222** | 1.13× |
| Late | 549 | 109 | 5.03× |
| spot/strike | 88 | 82 | 1.07× |
| invalid book | 73 | 73 | 1.00× |
| momentum floor | 18 | 18 | 1.00× |
| band / model / edge | 19 | 19 | — |
| **total** | 999 | — | — |

Census #3's normalized shares (Late 41% / Early 36.5%) are **line** shares. On the
unique-bracket basis that matters for a timing lever:

- **Early 222 unique (52% of unique rejects) vs Late 109 unique (25%)** — Early is
  the dominant REAL class on this tape, 2.7× its census-#2 share as Hermes flagged.
- But Late's 5× duplication is the final-minute re-eval spam (13–14 min-in = 265+215
  lines / 109 brackets). Late is a telemetry artefact; Early is 222 distinct brackets.

Early minutes-in: mean 3.03, uniform {0:37, 1:32, 2:49, 3:51, 4:48, 5:34, 6:1}.
Late minutes-in: mean 13.73, concentrated {13:265, 14:215} = final 1–2 min.

## 2. What the 222 Early-killed brackets actually are

Series distribution: **KXCRYPTOLEAD15M 79 (36%)**, ETH 10, NATGAS 9, EURUSD 9,
ZEC 8, SILVER 8, DOGE 8, WTI 7 — i.e. one-third of the Early class is the
no-spot-feed categorical series (CRYPTOLEAD) and another ~30% are the no-feed
FX/commodity series, exactly the census #3 spot/strike list (KXCRYPTOLEAD15M,
KXGBPUSD, KXBRENT, KXWTI, KXUSDMXN, KXNATGAS).

Lifecycle follow-up per bracket:
- **61 of 222** survived the window and died downstream — every one at a structural
  gate (spot/strike missing, invalid book), not at a timing gate.
- **161** died inside the early zone only.
- **0 admissions** on this tape; 29 `Bracket eval` lines (vs 21 in census #2's 7.2h),
  22 NET-POSITIVE across 14 unique tickers (XRP +16.89c, DOGE +10.53c, BTC +9.57c,
  SOL +5.60c…). Post-restart `paper pnl_pct` flat at −2.0% for 1,875 logged cycles.
  A "Trades=[1-9]" grep hit was verified false-positive: it is the pre-restart
  session's cumulative counter ending at 11:32:11Z (Trades=141 lifetime).

## 3. Decision: **KEEP ENTRY_WINDOW_START_MIN = 6** — the Early class is the no-feed problem wearing a timing costume

Three measured findings:

1. **The Early class is not a timing-opportunity loss; it is the no-feed-venue
   series bunching before minute 6.** 36% CRYPTOLEAD + ~30% FX/commodity series
   that can never clear the spot gate (census #3 spot/strike list, e7b469a poly
   corroboration). Bracket-open time is when the finder first surfaces them, so
   they die Early *now* and would die at spot/strike *later* — the 61/222 survivors
   died exactly there.
2. **Lowering START_MIN to 4 buys nothing on this tape either:** the 29 evals on
   this tape are dominated by real series (XRP +16.89c, DOGE +10.53c, BTC +9.57c…)
   and none admitted; the A/B I ran pre-restart already measured Trades=0 in both
   arms, and census #3's Hermes verdict ("timing tuning is exhausted") stands.
3. **Where the tape really changed: eval throughput.** 29 `Bracket eval` lines in
   ~5.5h post-restart vs 21 in 7.2h pre-restart — the book-ts refresh is letting
   more brackets reach the MAKER gates. The binding constraint moved from the
   *book* to the *spot gate + downstream admission*, exactly as db2eb5d's caveat
   predicted ("admits nothing today; hygiene + latency target").

## 4. The lever that would actually move this tape (evidence-backed, Tier-1 scope)

The Early share collapses with a single scan-weight change, not a timing change:
prune the never-tradeable series from `TARGET_SERIES` (CRYPTOLEAD15M and the
no-feed FX/commodity series). Effect estimate from this tape:
- spot/strike class: **88 lines / 82 unique** → most removed at the source (those
  brackets never enter the funnel),
- Early class: **~110 of 222 unique (≈50%)** removed (the CRYPTOLEAD + FX/commodity
  share of Early),
- invalid-book class unchanged (7 unique, slippage/latency, not structural).

That leaves Early = the real crypto series' early-window behaviour and Late = the
re-eval artefact — both already settled (KEEP 6, KEEP 11). The S-32 precedent
applies: measured family, zero candidates, narrow grammar, pinned tests.

**Recommendation: `TARGET_SERIES` prune of the no-feed series (Tier-1 to decide),
not an Early-boundary move.** Pyth-FX feed (the other standing option) would price
the FX/commodity series but does nothing for KXCRYPTOLEAD15M, which needs a
categorical spot definition — and it is a data-source decision, mine is not.

## 5. What this review does not do

No bound changed (KEEP 6, KEEP 11), no `TARGET_SERIES` edit, no restart, no code.
Tape read read-only via journalctl on the live unit. All five evidence deliveries
(Pyth-FX-or-prune) now point the same way; the decision is yours.