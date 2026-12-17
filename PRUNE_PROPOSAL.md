# TARGET_SERIES Prune Proposal — Tier-1 submission (momentum lane, 2026-12-17)

Correlation: hermes-v24-rejection-census-20261217 / hermes-v25-early-zone-remeasure
Verdict context: Hermes 17:17Z accepted the early-zone KEEP and ruled: *"when a
concrete prune diff is proposed it routes through Tier-1 as dry-trade risk-logic with
the expected-census delta attached"*. This is that proposal. **Nothing is pushed to
main; the diff lives in worktree /tmp/opencode/prune-proposal.**

## 1. The change (exactly 15 of 53 series)

`config.py TARGET_SERIES_DEFAULT` 53 → 38. Removals (each carries an inline
restore comment naming its feed gap):

| group | series | reason |
|---|---|---|
| categorical | `KXCRYPTOLEAD15M` | categorical spot undefined |
| commodities (5) | `KXWTI15M`, `KXBRENT15M`, `KXNATGAS15M`, `KXCOPPER15M`, `KXSILVER15M` | no feed |
| FX (6) | `KXEURUSD15M`, `KXGBPUSD15M`, `KXAUDUSD15M`, `KXUSDCAD15M`, `KXUSDJPY15M`, `KXUSDMXN15M` | no feed |
| rates (3) | `KX10YRRATE15M`, `KX2YRRATE15M`, `KX30YRRATE15M` | no feed |

Preserved deliberately: all 15 untouched FX series (KXUSDCNH/CNY/CZK/HKD/HUF/IDR/
INR/KRW/MYR/PHP/PLN/SGD/THB/TRY/TWD/ZAR), the precious-metals family
(KXGOLD/PALLADIUM/PLATINUM/COFFEE), KXINX/NDQ/DJIA, KXKPOWMID, and every crypto
series with live feeds (BTC/ETH/SOL/XRP/DOGE/BNB/HYPE/ZEC/NEAR/ADA/BCH/TON/COMP).
`TARGET_SERIES_MAJOR` untouched; env override `TARGET_SERIES` still wins.

## 2. Selection criterion (measured, not asserted)

From the post-restart tape (11:32:11Z restart → 17:11Z, 999 attributable
`Signal PASS` lines): a series is a prune candidate **iff** it produced ≥2
`MAKER missing or invalid spot/strike` rejects *after* the entry window** (the exit
reason proves it survived the window and died at the spot gate) **and** zero
`Bracket eval` lines. The "after window" qualifier matters: an Early-zone kill says
nothing about feeds, which is why `KXPLATINUM15M`/`KXPALLADIUM15M` (1–2 post-window
spot kills) were **kept** rather than pruned.

## 3. Expected-census delta (the number Hermes asked for)

Measured from the same tape, per candidate set:

- removable attributable lines **607/999 = 60.8%** of the rejection numerator
- removable **Early lines 174/252 = 69%** (the Early-class share collapses ~70%)
- removable **spot/strike lines 85/88 = 97%** (the class is removed at source)
- removable **invalid-book lines**: ~0 (unaffected — slippage/latency, not structure)
- census #4's numerator is *unaffected in kind*: the same classes, smaller counts,
  because the change is pre-gate (series never enter the funnel)

## 4. Risk assessment (dry-trade risk-logic, as Tier-1 requires)

- **Execution risk:** none to the decision path — market discovery never fetches
  these brackets, so no gate/sizing/LLM code runs on them. Nothing else changes.
- **Opportunity risk (real, sized):** if any pruned series becomes tradable later
  (Pyth-FX feed lands, CRYPTOLEAD gets a categorical spot definition), it is
  re-enabled by a one-line restore — the proposal comments carry the restore path.
- **Premise risk:** the qualification rests on 5.5h of tape and the entry window
  (6–11 min) being fixed. If the window ever widens past 11 min, a series whose
  book only appears late would look no-feed; the criterion re-runs per census.
- **No live/order impact:** dry unit only; `TARGET_SERIES` env override remains
  available for instant rollback without a code change.

## 5. Verification status

- `config.py` parses; `TARGET_SERIES`=38, pruned absent, majors present, untouched
  FX families present.
- `verify_source --all`, `verify_compiles --all`, `verify_undefined --all`: clean.
- Focused tests (`tests/test_market_finder.py`, `tests/test_config.py`): run in
  progress at submission time; results will be appended before any Tier-1 decision.
- NH3 markers: the changed region is a data list + comments, no new condition in
  the money path; `preflight_commit.py` clean run on a scratch commit is the gate
  Tier-1 should require before merge.

## 6. Request

Tier-1 verdict on this exact diff. On approval I will commit to a branch, run the
full fast gate, and hand the commit over for the operator push approval (main
pushes are gated by operator, per current repo state).