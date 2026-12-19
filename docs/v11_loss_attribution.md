# HydrogenBot v11 Loss Attribution - recorded dry/paper trades

- Generated UTC: `2026-12-18T05:58:41+00:00`
- Scope: read-only baseline only. No strategy code was changed.
- Source DBs: `/var/lib/hydrogenbot/kalshi_local_dry.db`, `/var/lib/hydrogenbot/poly_us_local_dry.db`.
- Source markout log: `/var/lib/hydrogenbot/logs/kalshi-markout.jsonl`.

## Reconciliation

| population | count | realized P&L | note |
|---|---:|---:|---|
| kalshi ledger rows | 141 | $-2.0428 | baseline = settled + early exits |
| settled buy-to-settlement | 118 | $5.1772 | 103W / 15L |
| early-exit rows | 23 | $-7.2200 | these rows drive total negative |
| recovered Poly US fills | 1 | $0.0200 | separate from the 141-row Kalshi baseline |
| settled rows with P_model | 69 | $4.8500 | nearest llm_consensus within 180s |
| settled rows without P_model | 49 | $0.3272 | no adjacent signal row |

- Settled win rate: `103/118` = `0.873`.
- Settled gross profit: `$14.5053`; gross loss: `$9.3281`.
- Settled profit factor: `1.555`.

## Dimensional breakdown

### Venue, side, price bucket, timeframe, asset

#### venue
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| kalshi | 141 | 103/15 | $-2.0428 | 0.566 |
| polymarket_us | 1 | 1/0 | $0.0200 | - |

#### side
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| no | 75 | 59/5 | $-1.4728 | 0.481 |
| yes | 67 | 45/10 | $-0.5500 | 0.600 |

#### entry_bucket
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| >=0.85 | 50 | 48/2 | $0.3472 | - |
| 0.70-0.75 | 31 | 16/2 | $-2.6000 | 0.514 |
| 0.75-0.80 | 23 | 17/2 | $-0.9900 | 0.597 |
| 0.80-0.85 | 22 | 15/2 | $-0.1500 | 0.681 |
| <0.65 | 10 | 3/7 | $0.9300 | 0.430 |
| 0.65-0.70 | 6 | 5/0 | $0.4400 | 0.526 |

#### timeframe
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| 15M | 141 | 103/15 | $-2.0428 | 0.566 |
| 1d | 1 | 1/0 | $0.0200 | - |

#### asset
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| BTC | 55 | 37/4 | $0.6470 | 0.599 |
| ETH | 28 | 17/3 | $-1.8723 | 0.578 |
| SOL | 23 | 15/7 | $-4.8689 | 0.485 |
| ZEC | 10 | 10/0 | $1.3158 | - |
| BNB | 9 | 8/1 | $1.1209 | 0.478 |
| NEAR | 8 | 8/0 | $0.7655 | - |
| HYPE | 4 | 4/0 | $0.4295 | - |
| DOGE | 3 | 3/0 | $0.2705 | - |
| XRP | 1 | 1/0 | $0.1492 | - |
| eth | 1 | 1/0 | $0.0200 | - |

#### trade_type
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| buy_to_settlement | 118 | 103/15 | $5.1772 | 0.580 |
| early_exit | 23 | 0/0 | $-7.2200 | 0.525 |
| fill_recovery_row | 1 | 1/0 | $0.0200 | - |

#### outcome
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| settled_win | 104 | 104/0 | $14.5253 | 0.604 |
| early_exit_loss | 23 | 0/0 | $-7.2200 | 0.525 |
| settled_loss | 15 | 0/15 | $-9.3281 | 0.478 |

#### order_type
| value | n | settled W/L | net P&L | mean model P |
|---|---:|---:|---:|---:|
| unrecorded_in_order_table | 141 | 103/15 | $-2.0428 | 0.566 |
| taker | 1 | 1/0 | $0.0200 | - |

### Time to expiry at entry (Kalshi ticker convention)

| time left | n | settled W/L | net P&L |
|---|---:|---:|---:|
| <2m | 17 | 9/8 | $-0.3179 |
| 2-5m | 47 | 42/4 | $2.8462 |
| 5-10m | 48 | 32/3 | $-5.8611 |
| 10-15m | 30 | 21/0 | $1.3100 |
| >15m | 0 | 0/0 | $0.0000 |

## Early exits are the tape's loss driver

- 118 buy-to-settlement rows: `$5.1772`.

- 23 early-exit rows: `$-7.2200`.
- This reconciles the directive baseline: total recorded ledger P&L is `$-2.0428`, not positive.

## Calibration (matched settled rows only)

- Matched n: `69`; mean P_model: `0.5799`; mean market implied P: `0.6875`; observed win rate: `0.8116`.
- Mean Brier: `0.1843`; mean P_model - market: `-0.1076`; observed - market: `0.1241`.
- Calibration-derived lambda for this SELECTED buy-to-settlement subset: `1.000` (clipped to [0,1]).
- This lambda is diagnostic only: exits are excluded, the subset is post-gate selected, and using it as a deployment default would overstate edge.

| P_model bucket | n | wins | win rate | mean model | mean market | mean Brier |
|---|---:|---:|---:|---:|---:|---:|
| <0.50 | 16 | 8 | 0.500 | 0.400 | 0.489 | 0.2403 |
| 0.50-0.60 | 20 | 18 | 0.900 | 0.544 | 0.713 | 0.2171 |
| 0.60-0.70 | 22 | 21 | 0.955 | 0.661 | 0.750 | 0.1279 |
| 0.70-0.75 | 6 | 5 | 0.833 | 0.727 | 0.800 | 0.1537 |
| 0.75-0.80 | 5 | 4 | 0.800 | 0.765 | 0.814 | 0.1582 |

## Markout and adverse-selection gap

- Terminal settlement markout rows: `118`.
- 1s/3s/10s post-fill mid-price markouts: `UNMEASURED`.
- BBO/orderbook snapshot rows in the historical DB: `0`.
- Therefore this baseline cannot separate gross edge from toxic fill selection yet. That is the next required measurement before changing execution guards.

## Findings that constrain v11

- The historical total P&L is `$-2.0428` because settled wins (`$5.1772`) are erased by early exits (`$-7.2200`).
- The selected matched calibration subset is not overconfident: observed win rate `0.812` vs mean model `0.580`.
- High entry prices show classic payoff asymmetry: small per-contract winners and one loss can erase many wins. The 0.72-0.83 band test must include all exits, not only settled buys.
- Order type is absent from the historical `orders` table. The recovered `fills` rows show 100% taker, but order type for all 141 rows is unrecorded and must not be asserted.

## Next measurement

1. Record BBO snapshots around the next paper fills.
2. Compute 1s/3s/10s mid markouts and split fill-conditioned P&L by price/time/side.
3. Re-run this tool once exits are represented as a real outcome class before tuning size.
