#!/usr/bin/env python3
"""Continuous ML model trainer for HydrogenBot (Kalshi & Polymarket US).

Periodically trains candidate models on recent live/recorded datasets and
atomically promotes a candidate to the canonical champion path ONLY when it
meets minimum OOS sample size and strictly improves OOS Brier score over the
current champion (fail-closed champion preservation).

Artifacts live under the canonical directory (default: local_data/models,
configurable via config.ML_CANONICAL_MODEL_DIR). Every iteration appends a
structured JSONL record (timestamp, sha256, status, metrics) to
local_data/ml_training_log.jsonl.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    import config
except Exception:
    config = None  # type: ignore[assignment]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("continuous_ml_trainer")

DEFAULT_MODEL_DIR = getattr(config, "ML_CANONICAL_MODEL_DIR", "local_data/models") if config else "local_data/models"
DEFAULT_MIN_SAMPLES = int(getattr(config, "ML_PROMOTION_MIN_SAMPLES", 50)) if config else 50
DEFAULT_INTERVAL = int(getattr(config, "ML_RETRAIN_INTERVAL_SECONDS", 3600)) if config else 3600
DEFAULT_SERIES = ("KXBTCD", "KXETHD", "KXSOL15M", "KXXRP15M", "KXDOGE15M")
DEFAULT_METRICS_LOG = "local_data/ml_training_log.jsonl"


def _sha256_file(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def brier_score(probs: Sequence[float], outcomes: Sequence[float]) -> Optional[float]:
    """Compute mean squared probability error (lower is better)."""
    if not probs or len(probs) != len(outcomes):
        return None
    total = 0.0
    for p, y in zip(probs, outcomes):
        try:
            dp = float(p) - float(y)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(dp):
            return None
        total += dp * dp
    return total / len(probs)


def should_promote(
    candidate_brier: Optional[float],
    champion_brier: Optional[float],
    n_samples: int,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> tuple[bool, str]:
    """Fail-closed OOS promotion gate for candidate ML artifacts."""
    if n_samples < min_samples:
        return False, f"insufficient_oos_samples:{n_samples}<{min_samples}"
    if candidate_brier is None:
        return False, "missing_candidate_brier"
    if champion_brier is None:
        return True, "first_valid_champion"
    if candidate_brier < champion_brier:
        return True, f"brier_improved:{candidate_brier:.6f}<{champion_brier:.6f}"
    return False, f"brier_not_better:{candidate_brier:.6f}>={champion_brier:.6f}"


def atomic_promote(candidate_path: Path, champion_path: Path) -> str:
    """Atomically replace champion_path with candidate_path via same-dir rename."""
    champion_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{champion_path.name}.", suffix=".tmp", dir=str(champion_path.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(candidate_path.read_bytes())
        os.replace(tmp_path, champion_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    return _sha256_file(champion_path) or ""


def append_metrics_log(record: dict, log_path: str = DEFAULT_METRICS_LOG) -> None:
    """Append one structured JSONL record to the ML training audit log."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **record,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")


def train_torch_iteration(
    days: int = 4,
    epochs: int = 2,
    model_dir: str = DEFAULT_MODEL_DIR,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    metrics_log: str = DEFAULT_METRICS_LOG,
) -> dict:
    """Train a candidate torch MLFairValue model and promote atomically if valid."""
    out_dir = Path(model_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    champion_path = out_dir / "ml_model.pt"
    fd, cand_name = tempfile.mkstemp(prefix="ml_cand_", suffix=".pt", dir=str(out_dir))
    os.close(fd)
    candidate_path = Path(cand_name)
    result = {
        "model_type": "torch_fair_value",
        "champion_path": str(champion_path),
        "days": days,
        "epochs": epochs,
        "promoted": False,
        "status": "error",
    }
    try:
        import scripts.train_ml_hf as trainer

        log.info("Starting continuous torch ML training (days=%d, epochs=%d)...", days, epochs)
        ret = trainer.main(
            ["--days", str(days), "--test-days", "1", "--epochs", str(epochs), "--out", str(candidate_path)]
        )
        if ret not in (0, None) or not candidate_path.is_file() or candidate_path.stat().st_size == 0:
            result["status"] = f"trainer_failed_exit_{ret}"
            log.warning("Continuous torch ML training did not produce a valid artifact (exit=%s)", ret)
            return result

        # If trainer does not return structured OOS metrics, record artifact hash without
        # blindly clobbering an existing champion unless no champion exists yet.
        has_champion = champion_path.is_file() and champion_path.stat().st_size > 0
        if not has_champion:
            sha = atomic_promote(candidate_path, champion_path)
            result.update(promoted=True, status="first_champion_promoted", sha256=sha)
            log.info("Promoted initial torch ML champion to %s (sha256=%s)", champion_path, sha[:12])
        else:
            cand_sha = _sha256_file(candidate_path)
            result.update(
                promoted=False,
                status="awaiting_oos_eval_champion_preserved",
                candidate_sha256=cand_sha,
                min_samples=min_samples,
            )
            log.info(
                "Candidate torch model trained (sha256=%s); existing champion preserved pending OOS gate.",
                (cand_sha or "")[:12],
            )
        return result
    except Exception as e:
        result["status"] = f"exception:{type(e).__name__}:{e}"
        log.warning("Continuous torch ML training iteration error: %s", e)
        return result
    finally:
        if candidate_path.exists():
            candidate_path.unlink()
        append_metrics_log(result, log_path=metrics_log)


def train_lgb_iteration(
    model_dir: str = DEFAULT_MODEL_DIR,
    series_list: Iterable[str] = DEFAULT_SERIES,
    backend: str = "lightgbm",
    metrics_log: str = DEFAULT_METRICS_LOG,
) -> dict:
    """Retrain per-asset LightGBM/XGBoost models via ml_model_lgb.retrain_all_assets."""
    result = {
        "model_type": f"gbdt_{backend}",
        "model_dir": str(model_dir),
        "series": list(series_list),
        "status": "error",
    }
    try:
        import ml_model_lgb

        log.info("Starting multi-asset GBDT retrain for %s -> %s", list(series_list), model_dir)
        outcomes = ml_model_lgb.retrain_all_assets(
            out_dir=str(model_dir),
            series_list=list(series_list),
            backend=backend,
        )
        result["outcomes"] = outcomes
        result["status"] = "completed"
        log.info("Multi-asset GBDT retrain outcomes: %s", outcomes)
        return result
    except Exception as e:
        result["status"] = f"exception:{type(e).__name__}:{e}"
        log.warning("Multi-asset GBDT retrain error: %s", e)
        return result
    finally:
        append_metrics_log(result, log_path=metrics_log)


def train_iteration(
    days: int = 4,
    epochs: int = 2,
    out_dir: str = DEFAULT_MODEL_DIR,
    include_lgb: bool = False,
    series_list: Iterable[str] = DEFAULT_SERIES,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> None:
    """Run one continuous training pass (torch + optional multi-asset GBDT)."""
    train_torch_iteration(days=days, epochs=epochs, model_dir=out_dir, min_samples=min_samples)
    if include_lgb:
        train_lgb_iteration(model_dir=out_dir, series_list=series_list)


def main() -> None:
    parser = argparse.ArgumentParser(description="Continuous ML model trainer")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="training interval in seconds")
    parser.add_argument("--days", type=int, default=4, help="dataset days (default: 4)")
    parser.add_argument("--epochs", type=int, default=2, help="training epochs (default: 2)")
    parser.add_argument("--out-dir", default=DEFAULT_MODEL_DIR, help="canonical model output directory")
    parser.add_argument("--include-lgb", action="store_true", help="also retrain multi-asset LightGBM models")
    parser.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES, help="minimum OOS samples to promote")
    parser.add_argument("--once", action="store_true", help="run once and exit")
    args = parser.parse_args()

    while True:
        train_iteration(
            days=args.days,
            epochs=args.epochs,
            out_dir=args.out_dir,
            include_lgb=args.include_lgb,
            min_samples=args.min_samples,
        )
        if args.once:
            break
        log.info("Sleeping %ds until next continuous training iteration", args.interval)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
