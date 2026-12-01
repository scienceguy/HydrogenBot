Beta backtesting findings - dry-run simulation pipeline validation
==================================================================

Scope
-----
Validated scripts/dryrun_growth_sim.py end-to-end on HF parquet data
(papylove/kalshi-15m-data, quote_history parquet, cached under /tmp/opencode/hf_cache).
Reused real code paths: signals.evaluate, risk.RiskManager (paper=True),
fees.buy_cash_out/sell_cash_in, trader._dry_run_fill_count rule.

Runs (all exit 0, no errors)
----------------------------
1. 5 days, 2026-07-23..2026-07-27:
     3080 market windows, 8 series
     signals attempted: 0 / fills: 0 / trades settled: 0
     PnL: $0.00 | win rate: n/a | trades/day: 0.0
     max drawdown: 0.00% | risk halt: False (never)

2. 10 days, 2026-07-23..2026-08-01:
     6854 market windows, 10 series
     signals attempted: 0 / fills: 0 / trades settled: 0
     PnL: $0.00 | win rate: n/a | trades/day: 0.0
     max drawdown: 0.00% | risk halt: False (never)

3. --taker with same ranges:
     Refuses: "--taker needs --collected" (HF parquet carries no underlying
     spot, so the model gate would price a historical strike against today's
     feed - a phantom edge). Exit code 2. Documented limitation, not a crash.

Fill / settlement logic (verified by code + tests)
--------------------------------------------------
Fill rule matches the documented rule: a resting maker bid fills only on a
minute where our side's ask <= entry price with counterparty depth > 0
(scripts/dryrun_growth_sim.py lines ~448-449); a taker crosses the ask at
placement and pays the taker fee.
Settlement uses the recorded outcome (expiration_value/result): payout =
1.0 if YES won else 0.0, flipped for the NO side, settled fee-free via
fees.sell_cash_in(contracts, payout, taker=False) (lines ~365-368).
Covered by tests/test_fill_simulation.py and tests/test_settle_pnl.py.

Why 0 trades (consistent and explainable)
-----------------------------------------
config.NO_ONLY=true blocks every YES entry (TradeSignal.is_trade is the
single entry choke point). ALLOW_NO_BUYS stays off unless explicitly
configured (config._default_allow_no_buys; .env.example line 11-13), which
blocks NO entries. With NO buys gated off pending the T17-03/T17-08 NO-side
floor study, neither side can trade - hence 0 signals, 0 fills, $0 PnL.
This is the intended v17 gated state, not a pipeline defect.

Best-case PnL from extended backtests
-------------------------------------
Measured best-case PnL: $0.00 across both date ranges (no trades under
current gating). No growth; days to $3.25M target = never.
Positive PnL cannot be measured until T17-08 (NO-only edge study) accepts a
market-clustered net-of-fee lower bound above zero and ALLOW_NO_BUYS is
turned on with recorded human approval. Per AGENTS.md, no gate was relaxed.

Focused tests
-------------
pytest tests/test_backtest_engine.py tests/test_chaos_injection.py
tests/test_latency_simulation.py tests/test_live_readiness_scorecard.py
tests/test_fill_simulation.py tests/test_settle_pnl.py -q
=> 104 passed.

Source gates (all clean, exit 0)
--------------------------------
scripts/verify_source.py --all   -> all clean
scripts/verify_compiles.py --all -> all clean
scripts/verify_undefined.py --all -> all clean
scripts/verify_operators.py      -> all clean

Dry / live parity
-----------------
Sim sets config.DRY_RUN = True at runtime (live .env ships DRY_RUN=false).
Same code path as live: config, fees, gates, risk, signals; same RiskManager
(initialize / max_trade_dollars / check with paper=True); same sizing caps.
No PAPER_PER_TRADE_PCT dry-only sizing in the sim. The only dry/live
differences are the execution adapter, key selection, state namespace, and
log paths; the sim is fully offline (no execution adapter).

Conclusion
----------
The simulation pipeline runs without errors across multiple date ranges,
fill/settlement logic matches the documented rule, all focused tests pass,
and all four source gates pass. The measured result is 0 trades / $0 PnL
because the NO-only strategy is gated off pending T17-08; this is consistent
and explainable. Next task: wait for T17-08 NO-only edge gate before
enabling NO buys and measuring real EV.
