#!/usr/bin/env python3
import contextlib
import fcntl
import json
import math
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

EXP_DIR = Path(__file__).resolve().parent.parent / "experiments"
TRACKER_PATH = EXP_DIR / "sigma_milestone_tracker.json"
LEADERBOARD_PATH = EXP_DIR / "sigma_leaderboard.jsonl"
SCRATCH_DIR = Path("/tmp/sigma-scratch")


def cleanup_scratch() -> None:
    """Remove runner scratch debris while preserving the shared zst_cache."""
    if not SCRATCH_DIR.exists():
        return
    cache = SCRATCH_DIR / "zst_cache"
    if cache.is_dir():
        for child in SCRATCH_DIR.iterdir():
            if child.name == "zst_cache":
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    else:
        shutil.rmtree(SCRATCH_DIR, ignore_errors=True)


@contextlib.contextmanager
def _ledger_lock():
    """Serialize leaderboard append + tracker update across worker processes."""
    lock_path = TRACKER_PATH.parent / ".sigma_ledger.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def record_experiment_result(
    exp_id: str,
    venue: str,
    strategy_name: str,
    params: dict,
    oos_trades: int,
    oos_net_ev: float,
    oos_net_pnl: float,
    simulated_terminal_equity: float,
    max_drawdown_pct: float,
    calmar_ratio: float,
    passed_stress_test: bool,
    outcome_source: str = "settlement_recorded",
) -> dict:
    venue = venue.lower()
    if venue not in {"kalshi", "polymarket_us"}:
        raise ValueError(f"Unsupported venue: {venue}")
    if not math.isfinite(float(oos_net_ev)) or not math.isfinite(float(oos_net_pnl)):
        raise ValueError("oos_net_ev and oos_net_pnl must be finite")

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "exp_id": exp_id,
        "venue": venue,
        "strategy_name": strategy_name,
        "params": params,
        "oos_trades": oos_trades,
        "oos_net_ev": round(oos_net_ev, 6),
        "oos_net_pnl": round(oos_net_pnl, 2),
        "simulated_terminal_equity": round(simulated_terminal_equity, 2),
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "calmar_ratio": round(calmar_ratio, 3),
        "passed_stress_test": passed_stress_test,
        "outcome_source": outcome_source,
    }

    with _ledger_lock():
        EXP_DIR.mkdir(parents=True, exist_ok=True)
        with LEADERBOARD_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
            f.flush()
            os.fsync(f.fileno())

        if TRACKER_PATH.exists():
            tracker = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
            venues = tracker.setdefault("venues", {})
            v_data = venues[venue]
            target = float(tracker["terminal_target_usd"])

            if (
                passed_stress_test
                and outcome_source == "settlement_recorded"
                and oos_trades >= 150
                and oos_net_ev > 0
                and simulated_terminal_equity > v_data["simulated_best_equity_usd"]
            ):
                v_data["simulated_best_equity_usd"] = round(simulated_terminal_equity, 2)
                v_data["active_champion_strategy"] = strategy_name
                v_data["best_oos_net_ev_per_trade"] = round(oos_net_ev, 6)
                v_data["best_oos_calmar"] = round(calmar_ratio, 3)

            # Recompute progress for BOTH venues on every record so the tracker
            # cannot drift (e.g. kalshi percent updated while poly stays stale).
            for venue_data in venues.values():
                live_eq = float(venue_data.get("live_verified_equity_usd", 0.0))
                pct = min(100.0, (live_eq / target) * 100.0) if target > 0 else 0.0
                venue_data["percent_to_target"] = round(pct, 4)
                if live_eq >= target:
                    venue_data["status"] = "REACHED"

            kalshi = venues.get("kalshi")
            poly = venues.get("polymarket_us")
            both_reached = bool(
                kalshi is not None and poly is not None
                and float(kalshi.get("live_verified_equity_usd", 0.0)) >= target
                and float(poly.get("live_verified_equity_usd", 0.0)) >= target
            )
            tracker["close_allowed"] = both_reached
            tracker["status"] = "COMPLETE" if both_reached else "ACTIVE_UNTIL_REACHED"
            fd, tmp_name = tempfile.mkstemp(prefix=".tracker_", suffix=".tmp", dir=str(TRACKER_PATH.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(tracker, indent=2) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, TRACKER_PATH)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    cleanup_scratch()
    return entry
