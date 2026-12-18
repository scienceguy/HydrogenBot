from __future__ import annotations

import argparse
import itertools
import json
import math
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

from tools.microstructure_features import OBI_COEFF

import fees


@dataclass(frozen=True)
class SweepConfig:
    venue: str  # "kalshi" or "polymarket_us"
    initial_equity: float
    entry_min_cents: int
    entry_max_cents: int
    kelly_fraction: float
    min_strike_z: float
    vwm_drift_max: float
    hurst_max: float
    expiry_cutoff_mult: float
    max_concurrent: int = 3
    min_net_edge_cents: float = 1.5
    # Order-book-imbalance weight applied on top of the loader's p_model
    # (which embeds the default +0.025). Swept empirically per arXiv
    # 2502.18625: fill likelihood negatively correlates with post-fill
    # returns, so the profitable OBI sign is an empirical question, not an
    # assumption. 0.025 = unchanged, 0.0 = neutral, negative = contrarian.
    ob_weight: float = 0.025
    # Settlement basis of the contracts traded: "averaged" (60-second
    # reference-price average) or "snapshot". Per arXiv 2606.31675,
    # snapshot-settled 5-minute contracts carry settlement-manipulation
    # risk (spot flow spikes into settlement, reversals after); averaging
    # removes it and 15m contracts show little manipulation even unaveraged.
    settlement_basis: str = "averaged"


@dataclass
class TradeEvent:
    timestamp: int
    market_id: str
    underlying: str       # BTC, ETH, SOL, XRP
    timeframe: str        # 5m, 15m, 1h, 1d
    side: str             # YES or NO
    target_price_cents: int
    p_model: float
    spot_price: float
    strike_price: float
    realized_vol_sec: float
    secs_to_expiry: float
    vwm_drift: float
    hurst: float
    outcome: int          # 1 if target side won at expiry, 0 if lost
    obi_l3: float = 0.0   # book imbalance aligned to the target side [-1, +1]


BASE_EXPIRY_CUTOFFS_SEC = {
    "5m": 45.0,
    "15m": 120.0,
    "1h": 300.0,
    "1d": 1800.0,
}

TF_DURATION_SEC = {"5m": 300, "15m": 900, "1h": 3600, "1d": 86400}


def compute_venue_fee_usd(venue: str, price_cents: int, contracts: int) -> float:
    if venue != "kalshi" or contracts <= 0 or price_cents <= 0:
        return 0.0
    p = price_cents / 100.0
    # Same fee call the traders price with (fees.py): buy_cash_out is the
    # executed cent-grid cash out, so the fee is its cash-out minus principal.
    # No series is in scope in the sweep (venue string only), so the standard
    # multiplier-1 model applies, the same default the traders use unwired.
    return fees.buy_cash_out(contracts, p) - contracts * p


def compute_strike_z_score(
    side: str,
    spot: float,
    strike: float,
    vol_per_sqrt_sec: float,
    secs_to_expiry: float,
) -> float:
    """Dimensionless distance-to-strike Z-score: log-return numerator over
    vol*sqrt(t), per Black-Scholes standardization. The original dollars-over-
    fractional-return form produced |z| ~ 1e4-1e5, degenerating the z gate
    into 'spot > strike' (found by Beta's rejection diagnosis, 2026-12-03)."""
    if secs_to_expiry <= 0 or vol_per_sqrt_sec <= 0 or strike <= 0 or spot <= 0:
        return 0.0
    log_ratio = math.log(spot / strike) if side == "YES" else math.log(strike / spot)
    return log_ratio / (vol_per_sqrt_sec * math.sqrt(secs_to_expiry))


def size_micro_bankroll_contracts(
    equity: float,
    price_cents: int,
    p_win: float,
    fee_per_contract: float,
    kelly_fraction: float,
    dd_scale: float,
) -> int:
    cost = (price_cents / 100.0) + fee_per_contract
    payout = 1.0 - cost
    if cost <= 0 or payout <= 0 or equity < cost:
        return 0

    b = payout / cost
    q = 1.0 - p_win
    full_kelly = (b * p_win - q) / b
    if full_kelly <= 0:
        return 0

    target_usd = equity * full_kelly * kelly_fraction * dd_scale
    min_floor_usd = cost if equity >= (cost * 8.0) else 0.0
    capped_usd = min(max(target_usd, min_floor_usd), equity * 0.15)
    return int(capped_usd // cost)


def run_single_backtest(
    events: Sequence[TradeEvent],
    cfg: SweepConfig,
) -> dict:
    equity = cfg.initial_equity
    peak_equity = equity
    max_dd = 0.0
    wins = 0
    trades = 0
    # Positions settle at window end: release_at[market_id] = entry ts + TF
    # duration. Without this, active_markets only ever grows and the
    # max_concurrent cap blocks everything after the first few trades.
    active_until: dict[str, int] = {}
    underlying_until: dict[str, list[int]] = {}
    returns: list[float] = []

    for ev in events:
        if active_until:
            active_until = {m: r for m, r in active_until.items() if r > ev.timestamp}
        if underlying_until:
            underlying_until = {u: [r for r in rs if r > ev.timestamp]
                                for u, rs in underlying_until.items() if rs}
        dd_pct = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0

        # Tiered Equity Shield
        if dd_pct >= 0.10:
            break
        elif dd_pct >= 0.06:
            if ev.timeframe in ("5m", "15m"):
                continue
            dd_scale = 0.35
            edge_buffer = 2.0
        elif dd_pct >= 0.03:
            dd_scale = 0.50
            edge_buffer = 1.5
        else:
            dd_scale = 1.0
            edge_buffer = 0.0

        if cfg.venue == "kalshi" and ev.timeframe == "5m" and equity < 20.0:
            continue

        # Settlement-manipulation guard (arXiv 2606.31675): never quote a
        # snapshot-settled 5-minute contract - settlement-time spot flow
        # spikes there, and the reversal after settlement eats the maker.
        if ev.timeframe == "5m" and cfg.settlement_basis != "averaged":
            continue

        if not (cfg.entry_min_cents <= ev.target_price_cents <= cfg.entry_max_cents):
            continue
        if ev.market_id in active_until:
            continue
        if len(active_until) >= cfg.max_concurrent:
            continue
        if len(underlying_until.get(ev.underlying, ())) >= 2:
            continue

        cutoff = BASE_EXPIRY_CUTOFFS_SEC[ev.timeframe] * cfg.expiry_cutoff_mult
        if ev.secs_to_expiry < cutoff:
            continue

        z_score = compute_strike_z_score(
            ev.side, ev.spot_price, ev.strike_price, ev.realized_vol_sec, ev.secs_to_expiry
        )
        if z_score < cfg.min_strike_z:
            continue
        if ev.vwm_drift > cfg.vwm_drift_max:
            continue
        if ev.hurst > cfg.hurst_max:
            continue

        single_fee = compute_venue_fee_usd(cfg.venue, ev.target_price_cents, 1)
        implied_prob = (ev.target_price_cents / 100.0) + single_fee
        # Re-center the OBI term around the configured weight: the loader's
        # p_model embeds +0.025*obi, so this leaves the default unchanged
        # and lets the sweep test neutral / contrarian signs.
        p_used = max(0.01, min(0.99, ev.p_model + (cfg.ob_weight - OBI_COEFF) * ev.obi_l3))
        net_edge_cents = (p_used - implied_prob) * 100.0
        if net_edge_cents < (cfg.min_net_edge_cents + edge_buffer):
            continue

        contracts = size_micro_bankroll_contracts(
            equity=equity,
            price_cents=ev.target_price_cents,
            p_win=p_used,
            fee_per_contract=single_fee,
            kelly_fraction=cfg.kelly_fraction,
            dd_scale=dd_scale,
        )
        if contracts <= 0:
            continue

        total_fee = compute_venue_fee_usd(cfg.venue, ev.target_price_cents, contracts)
        total_cost = contracts * (ev.target_price_cents / 100.0) + total_fee
        pnl = (contracts * 1.0 - total_cost) if ev.outcome == 1 else -total_cost

        prev_equity = equity
        equity += pnl
        peak_equity = max(peak_equity, equity)
        dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
        max_dd = max(max_dd, dd)

        release_at = ev.timestamp + TF_DURATION_SEC.get(ev.timeframe, 900)
        active_until[ev.market_id] = release_at
        underlying_until.setdefault(ev.underlying, []).append(release_at)

        trades += 1
        wins += ev.outcome
        returns.append(pnl / prev_equity if prev_equity > 0 else 0.0)

    net_return_pct = ((equity - cfg.initial_equity) / cfg.initial_equity) * 100.0
    calmar = (net_return_pct / 100.0) / max(max_dd, 0.01)
    downside = [r for r in returns if r < 0]
    downside_std = float(np.std(downside)) if len(downside) > 1 else 0.01
    sortino = (float(np.mean(returns)) / max(downside_std, 1e-4)) if returns else 0.0

    return {
        "venue": cfg.venue,
        "entry_band": f"{cfg.entry_min_cents}-{cfg.entry_max_cents}",
        "kelly": cfg.kelly_fraction,
        "min_z": cfg.min_strike_z,
        "vwm_max": cfg.vwm_drift_max,
        "hurst_max": cfg.hurst_max,
        "cutoff_mult": cfg.expiry_cutoff_mult,
        "ob_weight": cfg.ob_weight,
        "settlement_basis": cfg.settlement_basis,
        "final_equity": round(equity, 2),
        "net_return_pct": round(net_return_pct, 2),
        "max_dd_pct": round(max_dd * 100.0, 2),
        "calmar": round(calmar, 3),
        "sortino": round(sortino, 3),
        "trades": trades,
        "win_rate_pct": round((wins / trades) * 100.0, 2) if trades else 0.0,
    }


# Worker state for the process pool: the OOS fold slices are shipped once per
# worker via the initializer, because closures and per-task event payloads are
# not picklable / would be re-pickled per config.
_WORKER_SLICES: list[Sequence[TradeEvent]] = []


def _init_worker(oos_slices: list[Sequence[TradeEvent]]) -> None:
    global _WORKER_SLICES
    _WORKER_SLICES = oos_slices


def _eval_config(cfg: SweepConfig) -> dict:
    fold_metrics = [run_single_backtest(sl, cfg) for sl in _WORKER_SLICES]
    df_m = pd.DataFrame(fold_metrics)
    return {
        "venue": cfg.venue,
        "entry_band": f"{cfg.entry_min_cents}-{cfg.entry_max_cents}",
        "kelly": cfg.kelly_fraction,
        "min_z": cfg.min_strike_z,
        "vwm_max": cfg.vwm_drift_max,
        "hurst_max": cfg.hurst_max,
        "cutoff_mult": cfg.expiry_cutoff_mult,
        "ob_weight": cfg.ob_weight,
        "settlement_basis": cfg.settlement_basis,
        "oos_mean_return_pct": round(float(df_m["net_return_pct"].mean()), 2),
        "oos_worst_dd_pct": round(float(df_m["max_dd_pct"].max()), 2),
        "oos_mean_calmar": round(float(df_m["calmar"].mean()), 3),
        "oos_mean_sortino": round(float(df_m["sortino"].mean()), 3),
        "oos_total_trades": int(df_m["trades"].sum()),
        "oos_win_rate_pct": round(float(df_m["win_rate_pct"].mean()), 2),
    }


def walk_forward_sweep(
    events: Sequence[TradeEvent],
    configs: Iterable[SweepConfig],
    n_splits: int = 4,
    embargo_events: int = 25,
    max_workers: int | None = None,
) -> pd.DataFrame:
    """Purged walk-forward sweep ranking out-of-sample Calmar & drawdown protection."""
    n = len(events)
    fold_size = max(1, n // (n_splits + 1))
    oos_slices: list[Sequence[TradeEvent]] = []
    for k in range(1, n_splits + 1):
        start = k * fold_size + embargo_events
        end = min((k + 1) * fold_size, n)
        if start < end:
            oos_slices.append(events[start:end])

    if not oos_slices:
        oos_slices = [events]

    config_list = list(configs)

    if max_workers and max_workers > 1:
        with ProcessPoolExecutor(
            max_workers=max_workers, initializer=_init_worker, initargs=(oos_slices,)
        ) as pool:
            rows = list(pool.map(_eval_config, config_list))
    else:
        _init_worker(oos_slices)
        rows = [_eval_config(cfg) for cfg in config_list]

    res = pd.DataFrame(rows)
    valid = res[(res["oos_worst_dd_pct"] <= 8.0) & (res["oos_total_trades"] >= 10)]
    ranked = valid if not valid.empty else res
    return ranked.sort_values(
        by=["oos_mean_calmar", "oos_mean_sortino", "oos_mean_return_pct"],
        ascending=[False, False, False],
    ).reset_index(drop=True)


def build_bankroll_sweep_grid() -> list[SweepConfig]:
    grid: list[SweepConfig] = []
    # 1. Kalshi ($9.81) grid. ob_weight swept per arXiv 2502.18625 (the
    # profitable imbalance sign is empirical): +0.025 momentum, 0 neutral.
    for (emin, emax), kelly, z, vwm, hurst, cmult, obw in itertools.product(
        [(72, 84), (75, 85)],
        [0.15, 0.20],
        [1.10, 1.25, 1.40],
        [0.015, 0.025],
        [0.45, 0.50],
        [1.0, 1.25],
        [OBI_COEFF, 0.0],
    ):
        grid.append(
            SweepConfig(
                venue="kalshi",
                initial_equity=9.81,
                entry_min_cents=emin,
                entry_max_cents=emax,
                kelly_fraction=kelly,
                min_strike_z=z,
                vwm_drift_max=vwm,
                hurst_max=hurst,
                expiry_cutoff_mult=cmult,
                max_concurrent=2,
                min_net_edge_cents=2.0,
                ob_weight=obw,
            )
        )

    # 2. Polymarket US ($35.00) grid, ob_weight swept over all three signs.
    for (emin, emax), kelly, z, vwm, hurst, cmult, obw in itertools.product(
        [(70, 85), (72, 84)],
        [0.20, 0.25, 0.30],
        [0.90, 1.10, 1.25],
        [0.020, 0.030],
        [0.48, 0.52],
        [0.75, 1.0, 1.25],
        [OBI_COEFF, 0.0, -OBI_COEFF],
    ):
        grid.append(
            SweepConfig(
                venue="polymarket_us",
                initial_equity=35.00,
                entry_min_cents=emin,
                entry_max_cents=emax,
                kelly_fraction=kelly,
                min_strike_z=z,
                vwm_drift_max=vwm,
                hurst_max=hurst,
                expiry_cutoff_mult=cmult,
                max_concurrent=4,
                min_net_edge_cents=1.5,
                ob_weight=obw,
            )
        )
    return grid


def generate_synthetic_events(n_events: int = 800, seed: int = 42) -> list[TradeEvent]:
    rng = np.random.default_rng(seed)
    underlyings = ["BTC", "ETH", "SOL", "XRP"]
    timeframes = ["5m", "15m", "1h", "1d"]
    events: list[TradeEvent] = []
    for i in range(n_events):
        tf = timeframes[i % len(timeframes)]
        side = "YES" if i % 2 == 0 else "NO"
        price_cents = int(rng.integers(71, 85))
        p_model = min(0.96, (price_cents / 100.0) + float(rng.uniform(0.025, 0.075)))
        strike = 100.0
        spot = 100.8 if side == "YES" else 99.2
        outcome = 1 if rng.random() < p_model else 0
        events.append(
            TradeEvent(
                timestamp=1_764_720_000 + i * 15,
                market_id=f"MKT-{i}",
                underlying=underlyings[i % len(underlyings)],
                timeframe=tf,
                side=side,
                target_price_cents=price_cents,
                p_model=round(p_model, 4),
                spot_price=spot,
                strike_price=strike,
                realized_vol_sec=0.0003,
                secs_to_expiry=600.0 if tf != "5m" else 180.0,
                vwm_drift=float(rng.uniform(-0.01, 0.015)),
                hurst=float(rng.uniform(0.35, 0.48)),
                outcome=outcome,
            )
        )
    return events


def run_v11_tape_sweep(out_dir: Path) -> dict:
    """Run the v11 directive grid over the RECORDED dry-run tape.

    This is the v11 sweep surface the directive names: it delegates to the
    honest driver (tools.v11_sweep), which reuses the published baseline
    reconstruction (load_trades), applies the entry band and shrunk min-edge
    filters on recorded values, splits IS/OOS chronologically, and reports
    acceptance from tools.v11_sweep_metrics. Missing bases fail as missing;
    the recorded outcome on the 141-row tape is a measured NEGATIVE result
    (OOS in-band population empty; >=50 OOS unachievable at 43 max), which
    is recorded rather than tuned around. Run via: --v11-tape.
    """
    from tools.v11_loss_attribution import load_trades
    from tools.v11_sweep import load_day0_balance, run as v11_run

    trades, stats = load_trades()
    bankroll, provenance = load_day0_balance()
    report, json_path, md_path = v11_run(trades, out_dir, bankroll)
    print(f"load_trades stats: {stats}")
    print(f"day0 balance: {bankroll} {provenance}")
    print(f"split: {report['split']}")
    print(f"v10 OOS metrics: {json.dumps(report['v10']['oos_metrics'], default=str)}")
    for row in report["v11_grid"]:
        m = row["metrics"]
        print(
            f"edge>={row['model_min_edge_cents']} lam={row['prob_shrinkage_lambda']} "
            f"band={row['entry_band']} trades={m['trades']} "
            f"pnl={m['total_pnl_dollars']} accepted={m['accepted']} "
            f"failures={m['acceptance_failures']}"
        )
    print(f"wrote {json_path} and {md_path}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="HydrogenBot Dual-Side Favorite Maker Sweep Harness")
    parser.add_argument("--dry-run", action="store_true", help="Run walk-forward sweep and export winning JSON")
    parser.add_argument("--parquet-glob", type=str, default="", help="Glob pattern for historical L2 Parquet files")
    parser.add_argument("--output", type=str, default="artifacts/sweep_best_configs.json", help="Output JSON path")
    parser.add_argument("--v11-tape", action="store_true",
                        help="Run the v11 directive grid over the recorded dry-run tape "
                             "(honest driver; writes v11_sweep_real.{json,md} under --output)")
    args = parser.parse_args()

    if args.v11_tape:
        run_v11_tape_sweep(Path(args.output))
        return

    grid = build_bankroll_sweep_grid()
    best_by_venue: dict[str, dict] = {}

    for venue in ("kalshi", "polymarket_us"):
        venue_grid = [c for c in grid if c.venue == venue]
        if args.parquet_glob:
            from tools.parquet_event_loader import load_trade_events_from_parquet
            events = load_trade_events_from_parquet(args.parquet_glob, venue_filter=venue)
        else:
            events = generate_synthetic_events(n_events=3000, seed=42 if venue == "kalshi" else 99)

        ranked = walk_forward_sweep(events, venue_grid, n_splits=4, embargo_events=15, max_workers=2)
        if ranked.empty:
            best_by_venue[venue] = {"no_valid_config": True, "reason": "no configs evaluated"}
            continue
        # Only a config that passed the OOS risk gate (dd <= 8%, trades >= 10)
        # may be exported as "best" - the ranked table's fallback rows include
        # cap-violating configs, and shipping one as best would be dishonest.
        valid_rows = ranked[
            (ranked["oos_worst_dd_pct"] <= 8.0) & (ranked["oos_total_trades"] >= 10)
        ]
        if valid_rows.empty:
            top = ranked.iloc[0].to_dict()
            best_by_venue[venue] = {
                "no_valid_config": True,
                "reason": "no config met oos_worst_dd_pct<=8.0 and oos_total_trades>=10",
                "best_candidate": top,
            }
        else:
            best_by_venue[venue] = valid_rows.iloc[0].to_dict()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(best_by_venue, indent=2))
    print(f"Exported top walk-forward configs to {out_path}")


if __name__ == "__main__":
    main()
