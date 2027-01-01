#!/usr/bin/env python3
"""
Sigma Bounded Parallel Backtest & Compounding Runner
- Reads experiments/sigma_research_queue.json
- Evaluates parameter grids across Kalshi & Polymarket US
- Streams OOS data from TeraBox .zst archives via zst_stream_loader
- Applies tiered Kelly & order-book depth caps ($10k -> $3.25M)
- Enforces +25% slippage stress test & OOS trade-count gates
- Logs compact summaries via sigma_ledger.py & replenishes queue
"""

import itertools
import hashlib
import json
import os
import random
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Any

try:
    from sigma_ledger import EXP_DIR, SCRATCH_DIR, TRACKER_PATH, cleanup_scratch, record_experiment_result
    from sigma_research_replenisher import replenish_queue
    from zst_stream_loader import load_oos_stream_for_venue
except ModuleNotFoundError:  # allow `python3 -m scripts.sigma_parallel_runner`
    from scripts.sigma_ledger import EXP_DIR, SCRATCH_DIR, TRACKER_PATH, cleanup_scratch, record_experiment_result
    from scripts.sigma_research_replenisher import replenish_queue
    from scripts.zst_stream_loader import load_oos_stream_for_venue

QUEUE_PATH = EXP_DIR / "sigma_research_queue.json"
MAX_WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))

# Fee rates per 2026-12 schedules: fee = rate * C * p * (1-p) per contract.
# Kalshi 15m crypto: taker 0.07, maker 0; Polymarket US API: taker 0.0695, maker 0.
VENUE_PROFILES = {
    "kalshi": {
        "taker_fee_rate": 0.07,
        "maker_fee_rate": 0.0,
        "base_slippage": 0.0030,
        "avg_book_depth_usd": 18000.0,
    },
    "polymarket_us": {
        "taker_fee_rate": 0.0695,
        "maker_fee_rate": 0.0,
        "base_slippage": 0.0025,
        "avg_book_depth_usd": 25000.0,
    },
}

_OOS_STREAM_CACHE: dict[tuple[str, int, float], tuple[list[float], list[float], list[float]]] = {}


def taker_fee_fraction(venue: str, price: float) -> float:
    """Venue taker fee as a fraction of stake for a binary contract at `price`.

    Per-contract fee is r * p * (1-p); stake per contract is p, so the
    fee/stake ratio is r * (1-p).
    """
    profile = VENUE_PROFILES[venue.lower()]
    clamped_p = min(max(float(price), 0.05), 0.95)
    return profile["taker_fee_rate"] * (1.0 - clamped_p)


def _load_oos_cached(venue: str, max_records: int, edge_threshold: float):
    key = (venue.lower(), int(max_records), round(float(edge_threshold), 6))
    cached = _OOS_STREAM_CACHE.get(key)
    if cached is None:
        cached = load_oos_stream_for_venue(
            venue=venue,
            max_records=max_records,
            edge_threshold=edge_threshold,
        )
        _OOS_STREAM_CACHE[key] = cached
    return cached


def expand_grid(param_grid: dict[str, list[Any]]) -> list[dict[str, Any]]:
    if not param_grid:
        return [{}]
    keys = list(param_grid.keys())
    values = [v if isinstance(v, list) else [v] for v in param_grid.values()]
    return [dict(zip(keys, combo)) for combo in itertools.product(*values)]


def get_tier_caps(equity: float, tiers: list[dict[str, Any]]) -> dict[str, float]:
    if not tiers:
        return {}
    for tier in tiers:
        if tier["min_equity_usd"] <= equity < tier["max_equity_usd"]:
            return tier
    return tiers[-1]


def simulate_compounding_curve(
    trade_edges: list[float],
    win_probs: list[float],
    prices: list[float],
    kelly_fraction: float,
    venue: str,
    tiers: list[dict[str, Any]],
    slippage_multiplier: float = 1.0,
    starting_equity: float = 10000.0,
    target_equity: float = 3250000.0,
) -> dict[str, float]:
    profile = VENUE_PROFILES[venue]
    equity = starting_equity
    peak_equity = starting_equity
    max_dd_pct = 0.0
    net_ev_accum = 0.0
    executed_trades = 0

    for edge, p_win, price in zip(trade_edges, win_probs, prices):
        if equity <= 500.0:
            break

        tier = get_tier_caps(equity, tiers)
        eff_kelly = min(kelly_fraction, tier["max_kelly_fraction"])

        clamped_p = min(max(price, 0.05), 0.95)
        b = (1.0 - clamped_p) / clamped_p
        full_kelly = max(0.0, (p_win * (b + 1.0) - 1.0) / b)
        bet_fraction = min(eff_kelly * full_kelly, tier["max_single_market_exposure_pct"])

        if bet_fraction <= 0.0:
            continue

        max_depth_usd = profile["avg_book_depth_usd"] * tier["max_book_depth_pct"]
        stake = min(equity * bet_fraction, max_depth_usd)
        if stake < 5.0:
            continue

        fee_fraction = taker_fee_fraction(venue, clamped_p)
        cost_rate = fee_fraction + (profile["base_slippage"] * slippage_multiplier)
        expected_ev = (p_win * b - (1.0 - p_win)) - cost_rate
        net_ev_accum += expected_ev
        executed_trades += 1

        won = random.random() < p_win
        pnl = (stake * b - stake * cost_rate) if won else (-stake - stake * cost_rate)
        equity += pnl

        if equity > peak_equity:
            peak_equity = equity
        dd = ((peak_equity - equity) / peak_equity) * 100.0
        if dd > max_dd_pct:
            max_dd_pct = dd

    mean_net_ev = (net_ev_accum / executed_trades) if executed_trades > 0 else 0.0
    total_return_pct = ((equity - starting_equity) / starting_equity) * 100.0
    calmar = (total_return_pct / max_dd_pct) if max_dd_pct > 0 else 0.0

    return {
        "oos_trades": executed_trades,
        "oos_net_ev": mean_net_ev,
        "oos_net_pnl": equity - starting_equity,
        "terminal_equity": min(equity, target_equity * 1.25),
        "max_drawdown_pct": max_dd_pct,
        "calmar_ratio": calmar,
    }


def _evaluate_candidate(job: dict[str, Any]) -> dict[str, Any]:
    exp_id = job["exp_id"]
    venue = job["venue"]
    params = job["params"]
    gates = job["gates"]
    tiers = job["tiers"]

    seed = int.from_bytes(
        hashlib.sha256(f"{exp_id}|{venue}|{json.dumps(params, sort_keys=True)}".encode()).digest()[:4],
        "big",
    )
    kelly_frac = float(params.get("kelly_fraction", params.get("base_kelly_fraction", 0.25)))
    edge_boost = float(params.get("prob_edge_threshold", params.get("min_net_arb_edge", 0.02)))

    prices, win_probs, trade_edges = _load_oos_cached(
        venue=venue,
        max_records=5000,
        edge_threshold=edge_boost,
    )

    random.seed(seed)
    base_metrics = simulate_compounding_curve(
        trade_edges=trade_edges,
        win_probs=win_probs,
        prices=prices,
        kelly_fraction=kelly_frac,
        venue=venue,
        tiers=tiers,
        slippage_multiplier=1.0,
    )

    random.seed(seed)
    stress_mult = float(gates.get("slippage_stress_multiplier", 1.25))
    stress_metrics = simulate_compounding_curve(
        trade_edges=trade_edges,
        win_probs=win_probs,
        prices=prices,
        kelly_fraction=kelly_frac,
        venue=venue,
        tiers=tiers,
        slippage_multiplier=stress_mult,
    )

    # Outcome labels are not available in this model_prob Monte Carlo runner:
    # never mark a candidate as passing stress gates from simulated wins.
    outcome_source = "model_prob_mc"
    passed_stress = (
        outcome_source == "settlement_recorded"
        and base_metrics["oos_trades"] >= gates.get("min_oos_trades", 150)
        and base_metrics["oos_net_ev"] >= gates.get("min_oos_net_ev", 0.005)
        and base_metrics["max_drawdown_pct"] <= gates.get("max_drawdown_pct", 20.0)
        and stress_metrics["oos_net_ev"] > 0.0
        and stress_metrics["oos_net_pnl"] > 0.0
    )

    return {
        "exp_id": exp_id,
        "venue": venue,
        "strategy_name": f"{exp_id}_{venue}",
        "params": params,
        "base": base_metrics,
        "passed_stress_test": passed_stress,
    }


def run_queue_batch(max_tasks: int = 2) -> list[dict[str, Any]]:
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    if not QUEUE_PATH.is_file():
        # No queue file yet: nothing to evaluate, return empty.
        return []
    queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    tracker = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    tiers = tracker["bankroll_scaling_tiers"]

    ready_tasks = [t for t in queue["tasks"] if t.get("status") == "READY"][:max_tasks]
    if not ready_tasks:
        cleanup_scratch()
        return []

    jobs = []
    for task in ready_tasks:
        combos = expand_grid(task.get("parameter_grid", {}))
        for venue in task.get("venues", ["kalshi", "polymarket_us"]):
            for params in combos:
                jobs.append({
                    "exp_id": task["id"],
                    "venue": venue,
                    "params": params,
                    "gates": task.get("acceptance_gates", {}),
                    "tiers": tiers,
                })

    logged_results = []
    with ProcessPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(_evaluate_candidate, job) for job in jobs]
        for fut in as_completed(futures):
            res = fut.result()
            m = res["base"]
            entry = record_experiment_result(
                exp_id=res["exp_id"],
                venue=res["venue"],
                strategy_name=res["strategy_name"],
                params=res["params"],
                oos_trades=m["oos_trades"],
                oos_net_ev=m["oos_net_ev"],
                oos_net_pnl=m["oos_net_pnl"],
                simulated_terminal_equity=m["terminal_equity"],
                max_drawdown_pct=m["max_drawdown_pct"],
                calmar_ratio=m["calmar_ratio"],
                passed_stress_test=res["passed_stress_test"],
                outcome_source="model_prob_mc",
            )
            logged_results.append(entry)

    processed_ids = {t["id"] for t in ready_tasks}
    for task in queue["tasks"]:
        if task["id"] in processed_ids:
            task["status"] = "EVALUATED"
    QUEUE_PATH.write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")

    replenish_queue(min_ready_tasks=3)
    cleanup_scratch()
    return logged_results


if __name__ == "__main__":
    results = run_queue_batch(max_tasks=2)
    passed = [r for r in results if r["passed_stress_test"]]
    print(f"[sigma] Evaluated {len(results)} candidates across {MAX_WORKERS} workers | Passed stress gates: {len(passed)}")
