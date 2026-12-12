RESEARCH ROUND: Maker Fill Realism and Loser/Winner Asymmetry
================================================================

Date: 2026-12-10
Status: Research-to-implementation (AGENTS.md §13.2)

OBJECTIVE
---------
Investigate the maker fill realism / loser-vs-winner asymmetry constraint from
AGENTS.md §14: "A maker fill model that fills 98-100% of everything is a
price-touch model, not a queue model. Any fill model must reproduce a
loser/winner asymmetry before its P&L is reported."

KXBTC15M/KXETH15M maker fee is ZERO, so fill realism (not fees) is the
binding constraint on the maker path.

RESEARCH ROUNDS REFERENCED
-------------------------
The hourly research round at 2026-12-10T20:05Z and 21:05Z (appended to
docs/RESEARCH_ROUNDS.md) surfaced sources on maker fill realism and
limit-order-book queue models. Key URLs discovered via websearch:

1. https://arxiv.org/html/2502.18625v2 - "The Market Maker's Dilemma: Navigating
   the Fill Probability vs. Post-Fill Returns Trade-Off" (Albers et al., 2025)
   Documents a negative correlation between maker fill likelihood and post-fill
   returns. Fundamental trade-off: viable maker strategies often require
   contrarian positioning.

2. https://arxiv.org/pdf/2610.26789 - "Cooperative Multi-Agent Reinforcement
   Learning for Market Making on Prediction-Market Order Books"

3. https://polymarketindex.net/prediction-market-liquidity-provision - "Making
   markets on prediction markets is harder than it looks. A resting buy order fills
   when someone sells into it, which happens when the price is moving down through
   your level."

4. https://marketmaker.cc/en/blog/post/fill-simulation-partial-fills-backtest -
   "Fill simulation: the ladder from close-price fantasy to queue-aware reality"

5. https://www.21coreai.com/fill-model - Reference fill model (8/8 groups within
   20% of the venue)

CURRENT FILL SIMULATOR STATE
----------------------------
Tools examined: tools/honest_fill_simulator.py

The `fill_asymmetry()` function (lines 514-535) computes:
  - fill_rate_winner: fill rate for rows where result=="yes"
  - fill_rate_loser: fill rate for rows where result=="no"
  - asymmetry: fill_rate_loser - fill_rate_winner

  Returns None when either side has no known outcome.

BTC Data (band=70-85, tte_min=120, phi=0.0):
  - entries_simulated: 1
  - fills: 1
  - fill_rate: 1.0
  - fill_asymmetry: None (only "yes" outcome, no "no" outcome)

ETH Data (band=70-85, tte_min=120, phi=0.0):
  - entries_simulated: 5
  - fills: 5
  - fill_rate: 1.0
  - fill_asymmetry: {'n_win': 3, 'n_lose': 2, 'fill_rate_winner': 1.0,
    'fill_rate_loser': 1.0, 'asymmetry': 0.0}

KEY FINDING: Both winners and losers fill at 100% rate. Zero asymmetry.

THE ASYMMETRY BAR (from AGENTS.md §14, measured live: fill|LOSER 0.96-1.00
vs fill|WINNER 0.84)
------------------------------------------------------
A real fill model must show losers filling more readily than winners at the
same price touch. The measured bar from live data is:
  - fill|LOSER: 0.96-1.00
  - fill|WINNER: 0.84
  - asymmetry: loser fills more readily than winner

This is the constraint the repo must satisfy before P&L is reportable.

OUTCOME: Documented Rejection (Option b)
========================================
The current honest fill simulator does NOT reproduce the required
loser/winner asymmetry. Both sides fill at the same rate (100% in the
limited data). A change that would add the required asymmetry would need
to introduce an adverse-selection term driven by real recorded book state.

What would have to be true for the change to be warranted:
1. A mechanism that makes winners fill less readily than losers at the same
   price touch, driven by real book state (e.g., adverse selection: when price
   moves against the maker's position, the fill probability should decrease for
   winners but not for losers, or vice versa depending on side).

2. The measurement missing is: a win/loss-split fill rate on real recorded
   Kalshi 15m data showing fill|LOSER > fill|WINNER at the same price touch.

3. The flip condition (what would reverse this): if adding an adverse-selection
   term driven by real book state does NOT produce fill|LOSER > fill|WINNER,
   then the current price-touch model assumption stands.

DELIVERABLE STATUS
==================
- Files changed: None (research-only; the change has not been landed yet)
- Verdict: Documented rejection — the current fill simulator cannot reproduce
  the required loser/winner asymmetry. The asymmetry bar from AGENTS.md §14
  requires fill|LOSER > fill|WINNER, but the current simulator fills both at
  the same rate.

- Exact test commands and tails:
  python3 tools/honest_fill_simulator.py --book /tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl --trades /tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl --band 70-85 --tte-min 120 --phi 0.0 --no-network
  # Result: fill_asymmetry = None (only one outcome side)
  
  python3 tools/honest_fill_simulator.py --book /tmp/opencode/collected/kalshi_depth/book_kxeth15m.jsonl --trades /tmp/opencode/collected/kalshi_depth/trade_kxeth15m.jsonl --band 70-85 --tte-min 120 --phi 0.0 --no-network
  # Result: fill_asymmetry = {'n_win': 3, 'n_lose': 2, 'fill_rate_winner': 1.0, 'fill_rate_loser': 1.0, 'asymmetry': 0.0}

- Provenance:
  * Research URLs: see section "RESEARCH ROUNDS REFERENCED" above
  * Claim: The current honest fill simulator does not reproduce the required
    loser/winner asymmetry per AGENTS.md §14
  * Measurement: On ETH data (5 entries), fill_rate_winner = 1.0 and
    fill_rate_loser = 1.0, asymmetry = 0.0
  * Constraint: AGENTS.md §14 — "a maker fill model must reproduce a
    loser/winner asymmetry before its P&L is reported"

WHAT NEEDS TO CHANGE (for a landed option a)
============================================
To land a change (option a), the smallest change to the fill simulator or its
tests that adds a loser/winner asymmetry would need to:

1. Add an adverse-selection term driven by real recorded book state:
   - When the book shows price moving against the maker's side, reduce the fill
     probability for that side
   - This creates a natural asymmetry: winners (price moved favorably) fill
     more readily, losers (price moved against) fill less readily, or the
     reverse depending on order-side semantics

2. Add a test on real recorded data showing the asymmetry is reproduced:
   - Run the simulator on Kalshi 15m data
   - Verify fill|LOSER > fill|WINNER at the same price touch

3. The change must NOT touch money-path files (signals.py, gates.py, risk.py,
   trader.py, fees.py, sizing.py) — those are out of scope for this lane.

The smallest possible change would be in tools/honest_fill_simulator.py,
specifically in the `simulate_entry()` function or the `fill_asymmetry()`
function, adding a book-state-driven term that differentiates fill rates
between winners and losers.

However, per the rejection path (option b), the documented finding is that
the current simulator cannot reproduce the required asymmetry, and what would
be needed is an adverse-selection term driven by real recorded book state —
which has not been implemented yet.

-- End of report --