#!/usr/bin/env python3
"""
Sigma Continuous Research & Queue Replenisher
- Halts only when both Kalshi and Polymarket US reach $3,250,000
- Mutates top OOS winners from sigma_leaderboard.jsonl (evolutionary search)
- Ingests structured web-research hypotheses (GBM, ML, Trend, Kelly)
- Deduplicates & appends validated READY tasks to sigma_research_queue.json
"""

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

try:
    from sigma_ledger import EXP_DIR, LEADERBOARD_PATH, TRACKER_PATH
except ModuleNotFoundError:  # allow `python3 -m scripts.sigma_research_replenisher`
    from scripts.sigma_ledger import EXP_DIR, LEADERBOARD_PATH, TRACKER_PATH

QUEUE_PATH = EXP_DIR / "sigma_research_queue.json"
RESEARCH_INBOX_PATH = EXP_DIR / "sigma_web_research_inbox.jsonl"

VALID_CATEGORIES = {
    "GBM_MICROSTRUCTURE",
    "ML_SEQUENCE",
    "TREND_DETECTION",
    "KELLY_OPTIMIZATION",
    "CROSS_VENUE_LEAD_LAG",
    "VOLATILITY_REGIME",
}

CURATED_RESEARCH_TEMPLATES: list[dict[str, Any]] = [
    {
        "category": "ML_SEQUENCE",
        "title": "CatBoost + Temporal Convolution Micro-Volatility Breakout & Imbalance Decay",
        "venues": ["kalshi", "polymarket_us"],
        "research_focus": "Combining short-horizon realized tick variance ratios with asymmetric bid/ask queue depletion rates",
        "parameter_grid": {
            "vol_window_sec": [10, 30, 60],
            "imbalance_decay_half_life": [3.0, 8.0, 15.0],
            "prob_edge_threshold": [0.015, 0.025, 0.04],
            "kelly_fraction": [0.15, 0.25],
        },
    },
    {
        "category": "TREND_DETECTION",
        "title": "CUSUM Structural-Break Detector + Adaptive Exponential Moving Slope",
        "venues": ["kalshi", "polymarket_us"],
        "research_focus": "Detecting sudden probability regime shifts via symmetric CUSUM filters to avoid stale-quote adverse selection",
        "parameter_grid": {
            "cusum_threshold": [0.02, 0.04, 0.06],
            "slope_ema_span": [10, 25, 50],
            "prob_edge_threshold": [0.015, 0.03],
            "kelly_fraction": [0.15, 0.25],
        },
    },
    {
        "category": "GBM_MICROSTRUCTURE",
        "title": "Hawkes Self-Exciting Order-Flow Intensity + Pre-Expiry Gamma Skew",
        "venues": ["kalshi", "polymarket_us"],
        "research_focus": "Modeling trade arrival clustering intensity near 15m contract expiration to time maker vs taker execution",
        "parameter_grid": {
            "hawkes_decay_beta": [0.5, 1.5, 3.0],
            "expiry_cutoff_sec": [45, 90, 180],
            "prob_edge_threshold": [0.02, 0.035],
            "kelly_fraction": [0.15, 0.25],
        },
    },
    {
        "category": "KELLY_OPTIMIZATION",
        "title": "Drawdown-Constrained Fractional Kelly with Dynamic Edge-Confidence Scaling",
        "venues": ["kalshi", "polymarket_us"],
        "research_focus": "Scaling bet fraction dynamically by rolling OOS Brier-score calibration and current equity drawdown distance",
        "parameter_grid": {
            "brier_window_trades": [50, 100, 200],
            "base_kelly_fraction": [0.20, 0.30, 0.40],
            "dd_brake_pct": [8.0, 12.0, 15.0],
        },
    },
]


def _task_signature(category: str, title: str, grid: dict[str, Any]) -> str:
    payload = json.dumps({"c": category, "t": title, "g": grid}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _is_terminal_goal_reached() -> bool:
    if not TRACKER_PATH.exists():
        return False
    tracker = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    target = float(tracker.get("terminal_target_usd", 3250000.0))
    kalshi_eq = float(tracker["venues"]["kalshi"].get("live_verified_equity_usd", 0.0))
    poly_eq = float(tracker["venues"]["polymarket_us"].get("live_verified_equity_usd", 0.0))
    return kalshi_eq >= target and poly_eq >= target


def _mutate_top_champions(existing_sigs: set[str], max_mutations: int = 2) -> list[dict[str, Any]]:
    if not LEADERBOARD_PATH.exists():
        return []

    winners = []
    for line in LEADERBOARD_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("passed_stress_test") and row.get("oos_net_ev", 0.0) > 0:
            winners.append(row)

    winners.sort(key=lambda r: (r.get("calmar_ratio", 0.0), r.get("oos_net_ev", 0.0)), reverse=True)

    mutated_tasks = []
    for w in winners[:max_mutations]:
        base_params = w.get("params", {})
        refined_grid: dict[str, list[Any]] = {}
        for k, v in base_params.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                low = round(v * 0.9, 6)
                mid = v
                high = round(v * 1.1, 6)
                if isinstance(v, int):
                    vals = sorted({max(1, int(round(low))), mid, max(1, int(round(high)))})
                else:
                    vals = sorted({low, mid, high})
                refined_grid[k] = vals
            else:
                refined_grid[k] = [v]

        title = f"Evolutionary Refinement of {w['strategy_name']} (OOS EV={w['oos_net_ev']:.4f})"
        sig = _task_signature("KELLY_OPTIMIZATION", title, refined_grid)
        if sig in existing_sigs:
            continue

        mutated_tasks.append({
            "category": "KELLY_OPTIMIZATION",
            "title": title,
            "venues": [w["venue"]],
            "research_focus": f"Local +-10% neighborhood refinement & Kelly tuning around champion {w['strategy_name']}",
            "parameter_grid": refined_grid,
        })
        existing_sigs.add(sig)

    return mutated_tasks


def _consume_web_research_inbox() -> list[dict[str, Any]]:
    if not RESEARCH_INBOX_PATH.exists():
        return []

    items = []
    for line in RESEARCH_INBOX_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if obj.get("category") in VALID_CATEGORIES and isinstance(obj.get("parameter_grid"), dict):
                items.append(obj)
        except json.JSONDecodeError:
            continue

    RESEARCH_INBOX_PATH.write_text("", encoding="utf-8")
    return items


def replenish_queue(min_ready_tasks: int = 3) -> int:
    if _is_terminal_goal_reached():
        print("[sigma-replenisher] Both Kalshi and Polymarket US reached $3.25M. Halting replenishment.")
        return 0

    queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    tasks = queue.get("tasks", [])
    ready_count = sum(1 for t in tasks if t.get("status") == "READY")

    if ready_count >= min_ready_tasks:
        return 0

    existing_sigs = {
        _task_signature(t.get("category", ""), t.get("title", ""), t.get("parameter_grid", {}))
        for t in tasks
    }

    candidates: list[dict[str, Any]] = []
    candidates.extend(_consume_web_research_inbox())
    candidates.extend(_mutate_top_champions(existing_sigs, max_mutations=2))
    candidates.extend(CURATED_RESEARCH_TEMPLATES)

    next_num = len(tasks) + 1
    added = 0

    for cand in candidates:
        if ready_count + added >= min_ready_tasks + 2:
            break

        sig = _task_signature(cand["category"], cand["title"], cand["parameter_grid"])
        if sig in existing_sigs:
            continue

        new_task = {
            "id": f"EXP-{next_num:03d}",
            "priority": 1 if "Evolutionary" in cand["title"] else 2,
            "status": "READY",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "signature": sig,
            "category": cand["category"],
            "title": cand["title"],
            "venues": cand.get("venues", ["kalshi", "polymarket_us"]),
            "research_focus": cand.get("research_focus", ""),
            "parameter_grid": cand["parameter_grid"],
            "acceptance_gates": {
                "min_oos_trades": 150,
                "min_oos_net_ev": 0.005,
                "max_drawdown_pct": 20.0,
                "slippage_stress_multiplier": 1.25,
            },
        }
        tasks.append(new_task)
        existing_sigs.add(sig)
        next_num += 1
        added += 1

    queue["tasks"] = tasks
    QUEUE_PATH.write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")
    return added


if __name__ == "__main__":
    count = replenish_queue(min_ready_tasks=3)
    print(f"[sigma-replenisher] Added {count} new READY experiment tasks to queue.")
