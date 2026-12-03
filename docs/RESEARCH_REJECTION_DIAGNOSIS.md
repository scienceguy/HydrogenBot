# Research Integration: Why Maker Candidates Fail the Rejection Gate

## Binding gate (rejection diagnosis)

Every maker candidate fails the Wilson-derived 95% EV lower bound with the
>=100-trade minimum (alpha-maker-oos-validation: pooled +1.24c EV, Wilson EV
LB -19.7c, 21 fills). Root cause is adverse selection: fills cluster on the
losing side (win rate 96.7% -> 91.2% at ask-1; maker at ask-1 nets -4.06c/trade
at 36.5% fill). The research attacks (a) WHICH fills we get, (b) WHERE we
quote, (c) WHICH contracts are quotable.

## Sources and targets (finding -> repo artifact)

1. arXiv 2502.18625 (Maker's Dilemma): fills and post-fill returns are
   negatively correlated; viable makers quote contrarian to imbalance. ->
   tools/microstructure_features.py (OBI sign), sweep_harness.py (gate).
2. arXiv 2407.16527 (Negative Drift of a Limit Order Fill): fills coincide
   with adverse moves; measurable as a markout. -> sweep_harness.py (momentum
   gate), poly_us_trader.py (quote cancel).
3. arXiv 2606.31675: snapshot-settled 5m contracts are manipulable;
   60s-average settlement removes it; 15m largely clean. -> sweep_harness.py
   (per-contract guard), recorded_to_parquet.py (settlement_basis column).
4. arXiv 2607.17991 (Optimal MM in Prediction Markets): spread is liquidity
   compensation; quote-mid skew follows inventory and edge. ->
   poly_us_trader.py (reservation-price quoting, binary clamped).
5. SSRN 7217640 (Wealth Transfer in Prediction Markets): makers +1.12%/trade,
   takers -1.12%; execution role, not skill. -> tools/sweep_harness.py
   (paired taker-vs-maker acceptance gate).

## Finding -> parameter/gate change -> verification

### 1. Contrarian OBI gate (2502.18625)

Change: sweep_harness requires cfg.ob_weight <= 0 for maker configs (p_used
falls when the book leans toward our side); obi_l3 in
microstructure_features is already signed to the target side.
Verify: on artifacts/recorded_kalshi.parquet (87,311 rows, 93 markets), join
each entry tick to outcome; bucket by entry obi_l3 sign vs target side; report
win rate and Wilson EV LB per bucket. Accept only if the contrarian bucket's
LB beats the aligned bucket by >= 2c. Walk-forward: even/odd-minute split.

### 2. Markout drift gate + quote cancel (2407.16527)

Change: recorded_to_parquet emits pre-entry mid drift (new column); sweep_harness
skips entries when drift exceeds a new cfg.max_drift (default off);
poly_us_trader cancels a resting quote when spot drift since posting crosses
that threshold (cancel-advantage mechanism).
Verify: replay the -4.06c ask-1 case with the gate on/off; report fill rate,
win rate, Wilson EV LB both ways. Accept only if LB improves and fills/day
still extrapolates to the >=100-trade horizon.

### 3. Settlement-basis guard per contract (2606.31675)

Change: recorded_to_parquet emits settlement_basis per market (snapshot vs
60s-averaged) from venue metadata; sweep_harness replaces the config-flag
check with a per-event check (15m passes, snapshot 5m excluded).
Verify: on recorded_kalshi.parquet, compute post-settlement spot reversal
(settlement-minute spot vs 60s average) per class; confirm the manipulation
signature exists only in snapshot rows and excluded rows are the negative-EV
tail; compare sweep OOS metrics with/without snapshot rows.

### 4. Inventory-skewed reservation price (2607.17991)

Change: poly_us_trader: r = p_fair - q * gamma * sigma * T, clamped to [0,1];
spread stays from existing band logic. One new parameter (gamma).
Verify: replay the 93 recorded markets with gamma in {0, 0.5, 1, 2}; report
max drawdown and Wilson EV LB per gamma; pick gamma on walk-forward only.

### 5. Paired taker-vs-maker acceptance (SSRN 7217640)

Change: sweep_harness runs each config as both taker-at-ask and maker; OOS
acceptance adds: maker EV LB > taker EV LB under identical gates (relative
criterion, not absolute-only).
Verify: paired table on recorded_kalshi.parquet; the known taker baseline
(-1.388c/contract, negative in every 10c bucket) is the bar. If no config
passes, "maker stays disabled behind the T17-21 flag" is a pass, not a failure.
## Order of work

3 (data column, unblocks 1/2/5) -> 1 -> 2 -> 5 -> 4. Every change needs TDD, independent review, and Orchestrator approval (rule 7).
