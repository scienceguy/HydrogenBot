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


def _write_metrics_atomic(metrics_path: Path, metrics: dict) -> None:
    """Atomically write metrics json via tmp + os.replace (reuse atomic write pattern)."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{metrics_path.name}.", suffix=".tmp",
                                    dir=str(metrics_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tmp_path.open("w") as f:
            json.dump(metrics, f, sort_keys=True, indent=2)
        os.replace(tmp_path, metrics_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _read_champion_brier(metrics_path: Path) -> tuple[Optional[float], str]:
    """Read champion oos_brier from metrics json with strict validation.

    Returns (oos_brier, reason). reason is "ok" on success, or a failure reason.
    Validation rules (fail-closed): file missing/unreadable/json parse fail/
    oos_brier missing/null/non-finite -> None, reason "champion_metrics_unreadable".
    """
    if not metrics_path.is_file():
        return None, "champion_metrics_unreadable"
    try:
        with metrics_path.open() as f:
            m = json.load(f)
    except Exception:
        return None, "champion_metrics_unreadable"
    brier = m.get("oos_brier")
    if brier is None:
        return None, "champion_metrics_unreadable"
    try:
        brier = float(brier)
    except (TypeError, ValueError):
        return None, "champion_metrics_unreadable"
    if not math.isfinite(brier):
        return None, "champion_metrics_unreadable"
    return brier, "ok"


def _evaluate_torch_oos(candidate_path: Path, champion_path: Path, days: int,
                       test_days: int = 1, gap_days: int = 1,
                       min_samples: int = DEFAULT_MIN_SAMPLES) -> tuple:
    """Compute OOS Brier for candidate vs champion via train_ml_hf helpers.

    Chronological split with >=1 day gap (train older, gap unused, test newest);
    train-only normalization is automatic (MLFairValue has no explicit
    standardization -- row_to_features feeds raw scales). Returns
    (candidate_brier, champion_brier, n_oos, reason). On any exception or
    insufficient data returns (None, None, n, reason) -- fail-closed.
    """
    try:
        import scripts.train_ml_hf as trainer
        import torch
        from ml_model import MLFairValue

        load_days = days + gap_days + test_days + 2  # extra margin for gap
        fv, res = trainer.load_frames(load_days)
        df = trainer.prepare(fv, res)

        all_days = sorted(df.day.unique())
        if len(all_days) < test_days + gap_days + 5:
            return None, None, 0, f"insufficient_days:{len(all_days)}"

        # Chronological split with gap:
        #   train = all_days[:-test_days-gap_days]
        #   gap   = all_days[-test_days-gap_days:-test_days]  (unused)
        #   test  = all_days[-test_days:]
        train_days_set = set(all_days[:-test_days - gap_days])
        test_days_set = set(all_days[-test_days:])

        train_df = df[df.day.isin(train_days_set)].reset_index(drop=True)
        test_df = df[df.day.isin(test_days_set)].reset_index(drop=True)

        if len(test_df) < min_samples:
            return None, None, len(test_df), f"insufficient_oos_samples:{len(test_df)}<{min_samples}"

        # Candidate Brier (model already trained by trainer.main)
        model = MLFairValue.load(str(candidate_path))
        with torch.no_grad():
            X = trainer.feature_matrix(test_df)
            p_cand = torch.sigmoid(model(torch.from_numpy(X))).numpy()
        brier_cand, _ = trainer.calibration(test_df, p_cand, "candidate")

        # Champion Brier (if exists)
        brier_champ = None
        if champion_path.is_file() and champion_path.stat().st_size > 0:
            champ_model = MLFairValue.load(str(champion_path))
            with torch.no_grad():
                p_champ = torch.sigmoid(champ_model(torch.from_numpy(X))).numpy()
            brier_champ, _ = trainer.calibration(test_df, p_champ, "champion")

        return brier_cand, brier_champ, len(test_df), "ok"
    except Exception as e:
        log.warning("Torch OOS evaluation failed: %s", e)
        return None, None, 0, f"eval_error:{type(e).__name__}:{e}"


def _fetch_lgb_rows(series: str, minutes: int = 60, limit: int = 50) -> list:
    """Fetch labeled rows for LGB (mirrors ml_model_lgb.train_from_history row
    building) with a `_close_ts` key for chronological ordering."""
    import crossvenue_history as ch
    from binance_feed import prob_above
    from datetime import datetime

    evs = ch.settled_events(series, limit=limit)
    if not evs:
        return []

    asset = ch.SERIES_ASSET[series]
    symbol = f"{asset}USDT"

    rows = []
    for ev in evs:
        close_ts = int(datetime.fromisoformat(
            ev["close_time"].replace("Z", "+00:00")).timestamp())
        start_ts = close_ts - minutes * 60
        settle = float(ev["expiration_value"])

        spots = ch.spot_closes(symbol, start_ts, close_ts)
        if not spots:
            continue

        if settle <= 0:
            continue
        near = {s: t for s, t in ev["strikes"].items()
                if abs(s - settle) / settle < 0.02}
        if len(near) < 4:
            continue

        sigma_by_minute = ch.sigma_curve(symbol, start_ts, close_ts)

        for strike in sorted(near):
            ticker = near[strike]
            for c in ch.candles(ticker, series, start_ts, close_ts):
                ts = int(c["end_period_ts"])
                bid = ch._ohlc(c.get("yes_bid"))
                ask = ch._ohlc(c.get("yes_ask"))
                if bid is None or ask is None or ask < bid or ask - bid > 0.08:
                    continue
                mid = (bid + ask) / 2.0
                if not 0.0 < mid < 1.0:
                    continue
                spot = spots.get(ts - 60)
                if spot is None:
                    continue
                mins_left = (close_ts - ts) / 60.0
                if mins_left <= 0:
                    continue
                sigma = sigma_by_minute.get(ts) or 0.0007
                rows.append({
                    "strike": float(strike),
                    "spot": spot,
                    "sigma": sigma,
                    "kalshi": mid,
                    "spread": ask - bid,
                    "fair": prob_above(spot, float(strike), sigma, mins_left),
                    "minutes_left": mins_left,
                    "settled_yes": 1.0 if settle > float(strike) else 0.0,
                    "_close_ts": close_ts,
                })
    return rows


def _train_eval_lgb_series(series: str, out_dir: str, backend: str,
                           min_samples: int, metrics_log: str) -> dict:
    """Train one LGB candidate with a chronological train/test split (no shuffle
    at the train/test boundary; ml_model_lgb's internal calibration split may
    shuffle -- noted as a limitation requiring a separate ml_model_lgb.py patch),
    evaluate OOS Brier, and gate the write.

    Fail-closed: if a champion artifact (.pkl) exists but its metrics json is
    missing/unreadable/non-finite/null, do NOT promote (reason
    champion_metrics_unreadable) -- prevents should_promote(cand, None) from
    returning first_valid_champion and clobbering the champion without comparison.
    Metrics json is written atomically (tmp + os.replace).
    """
    import ml_model_lgb as lgb_mod
    import numpy as np

    out_dir = Path(out_dir)
    champion_path = out_dir / f"ml_model_lgb_{series}.pkl"
    metrics_path = out_dir / f"ml_model_lgb_{series}.json"
    result = {"series": series, "model_type": f"gbdt_{backend}",
              "status": "error", "promoted": False}

    # Load champion Brier with strict validation (fail-closed).
    champion_brier, champion_reason = _read_champion_brier(metrics_path)
    has_champion = champion_path.is_file() and champion_path.stat().st_size > 0
    if has_champion and champion_brier is None:
        result.update(promoted=False,
                     status=f"champion_metrics_unreadable:{champion_reason}",
                     champion_oos_brier=None, n_oos=0, promotion_reason="champion_metrics_unreadable")
        log.info("LGB %s: champion artifact exists but metrics unreadable (%s) "
                 "-- keeping champion (fail-closed)", series, champion_reason)
        append_metrics_log(result, log_path=metrics_log)
        return result

    # Fetch rows and chronologically split (no shuffle at train/test boundary)
    rows = _fetch_lgb_rows(series)
    n = len(rows)
    if n < 20:
        result.update(promoted=False, status=f"insufficient_rows:{n}",
                     champion_oos_brier=champion_brier, n_oos=0)
        log.warning("LGB %s: insufficient rows (%d) -- keeping champion", series, n)
        append_metrics_log(result, log_path=metrics_log)
        return result

    rows_sorted = sorted(rows, key=lambda r: r.get("_close_ts", 0))

    # Strict chronological split with gap>=1 row between train and test.
    # Test window = last 20% of rows. Gap = at least 1 row (strictly separates
    # train from test so max(train ts) < min(test ts)).
    test_count = max(min_samples, math.ceil(0.1 * n))
    gap_rows = 1
    if n < test_count + gap_rows + max(min_samples, 1):
        result.update(promoted=False, status="insufficient_split",
                     champion_oos_brier=champion_brier, n_oos=0)
        log.warning("LGB %s: insufficient data for strict chronological split "
                    "(n=%d) -- keeping champion", series, n)
        append_metrics_log(result, log_path=metrics_log)
        return result

    split_point = n - test_count
    test_rows = rows_sorted[split_point:]
    train_rows = rows_sorted[:split_point - gap_rows]

    if len(train_rows) < min_samples:
        result.update(promoted=False,
                     status=f"insufficient_train:{len(train_rows)}<{min_samples}",
                     champion_oos_brier=champion_brier, n_oos=len(test_rows))
        log.warning("LGB %s: insufficient train rows (%d<%d) -- keeping champion",
                    series, len(train_rows), min_samples)
        append_metrics_log(result, log_path=metrics_log)
        return result

    if len(test_rows) < min_samples:
        result.update(promoted=False,
                     status=f"insufficient_test:{len(test_rows)}<{min_samples}",
                     champion_oos_brier=champion_brier, n_oos=len(test_rows))
        log.warning("LGB %s: insufficient test rows (%d<%d) -- keeping champion",
                    series, len(test_rows), min_samples)
        append_metrics_log(result, log_path=metrics_log)
        return result

    # Verify no overlap: max train ts < min test ts
    max_train_ts = max(r.get("_close_ts", 0) for r in train_rows)
    min_test_ts = min(r.get("_close_ts", 0) for r in test_rows)
    if max_train_ts >= min_test_ts:
        result.update(promoted=False,
                     status="split_overlap:train_ts_ge_test_ts",
                     champion_oos_brier=champion_brier, n_oos=len(test_rows))
        log.error("LGB %s: train/test split overlap detected -- keeping champion", series)
        append_metrics_log(result, log_path=metrics_log)
        return result

    # Train-only normalization: spot/sigma medians from train rows only
    spot_median = float(np.median([r["spot"] for r in train_rows]))
    sigma_median = float(np.median([r["sigma"] for r in train_rows]))

    # Train candidate on train rows (ml_model_lgb internal calibration split may
    # shuffle -- noted limitation; train/test boundary is chronological and
    # test_rows were never seen by the model)
    try:
        model = lgb_mod.train_labeled(train_rows, spot_median, sigma_median,
                                     epochs=300, lr=0.05, asset=series,
                                     backend=backend)
    except Exception as e:
        result.update(promoted=False, status=f"train_error:{type(e).__name__}",
                     n_oos=len(test_rows), champion_oos_brier=champion_brier)
        log.warning("LGB %s: train error %s -- keeping champion", series, e)
        append_metrics_log(result, log_path=metrics_log)
        return result

    # Evaluate OOS on test rows
    test_probs = [model.predict_proba(r, r["spot"], r["sigma"], r["minutes_left"])
                  for r in test_rows]
    test_y = [r["settled_yes"] for r in test_rows]
    candidate_brier = brier_score(test_probs, test_y)

    if candidate_brier is None:
        result.update(promoted=False, status="missing_candidate_brier",
                     n_oos=len(test_rows), champion_oos_brier=champion_brier)
        log.warning("LGB %s: missing candidate Brier -- keeping champion", series)
        append_metrics_log(result, log_path=metrics_log)
        return result

    # Gate: only write if candidate Brier < champion Brier.
    # champion_brier validated above; if None (no champion), should_promote's
    # first_valid_champion path applies.
    promote, reason = should_promote(candidate_brier, champion_brier,
                                    len(test_rows), min_samples)

    if promote:
        # Save candidate to temp, atomic_promote to champion
        fd, tmp_name = tempfile.mkstemp(prefix="lgb_cand_", suffix=".pkl",
                                      dir=str(out_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            model.save(str(tmp_path))
            sha = atomic_promote(tmp_path, champion_path)
            new_metrics = {
                "oos_brier": candidate_brier,
                "n_oos": len(test_rows),
                "champion_oos_brier": champion_brier,
                "promotion_reason": reason,
                "series": series,
                "backend": backend,
            }
            # Write metrics atomically (tmp + os.replace)
            _write_metrics_atomic(metrics_path, new_metrics)
            result.update(promoted=True, status="promoted_after_oos_gate",
                         sha256=sha, n_oos=len(test_rows),
                         oos_brier=candidate_brier,
                         champion_oos_brier=champion_brier,
                         promotion_reason=reason)
            log.info("LGB %s: promoted after OOS gate (%s)", series, reason)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()
    else:
        result.update(promoted=False,
                     status=f"oos_gate_failed_champion_preserved:{reason}",
                     n_oos=len(test_rows), oos_brier=candidate_brier,
                     champion_oos_brier=champion_brier, promotion_reason=reason)
        log.info("LGB %s: champion preserved (OOS gate: %s)", series, reason)

    append_metrics_log(result, log_path=metrics_log)
    return result


def train_torch_iteration(
    days: int = 4,
    epochs: int = 2,
    model_dir: str = DEFAULT_MODEL_DIR,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    metrics_log: str = DEFAULT_METRICS_LOG,
) -> dict:
    """Train a candidate torch MLFairValue model and promote atomically IF AND
    ONLY IF it passes the OOS gate (should_promote) -- including the first
    champion, which also requires a valid OOS eval (no blind first promotion).

    Fail-closed: any exception or insufficient OOS samples keeps the champion
    (or creates none) and logs, continuing.
    """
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
        "n_oos": 0,
        "oos_brier": None,
        "champion_oos_brier": None,
        "promotion_reason": None,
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

        # NEW: OOS evaluation BEFORE any promotion (first champion too).
        brier_cand, brier_champ, n_oos, eval_reason = _evaluate_torch_oos(
            candidate_path, champion_path, days,
            test_days=1, gap_days=1, min_samples=min_samples,
        )
        result.update(n_oos=n_oos, oos_brier=brier_cand,
                     champion_oos_brier=brier_champ, eval_reason=eval_reason)

        # Fail-closed: OOS eval unavailable or insufficient -> keep champion
        # (or create none if no champion exists). No blind first promotion.
        if n_oos < min_samples or brier_cand is None:
            result["status"] = f"oos_eval_failed:{eval_reason}"
            log.warning("Torch OOS eval failed/incomplete (%s); champion preserved "
                        "(or none created)", eval_reason)
            return result

        # Gate: call should_promote BEFORE any promotion
        promote, reason = should_promote(brier_cand, brier_champ, n_oos, min_samples)
        result["promotion_reason"] = reason

        if promote:
            sha = atomic_promote(candidate_path, champion_path)
            result.update(promoted=True, status="promoted_after_oos_gate", sha256=sha)
            log.info("Promoted torch champion after OOS gate: %s (sha256=%s)",
                     reason, sha[:12])
        else:
            result.update(promoted=False, status="oos_gate_failed_champion_preserved")
            log.info("Torch champion preserved (OOS gate: %s)", reason)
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
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> dict:
    """Gated multi-asset GBDT retrain: per-series chronological split, OOS Brier
    gate, and champion preservation. Missing metrics json = keep champion
    (fail-closed). Only writes an artifact when its OOS Brier beats the
    existing artifact's recorded Brier. NOTE: ml_model_lgb.py currently uses a
    shuffled train_test_split for its internal calibration split (no
    chronological/no-shuffle param exists) -- that requires a separate
    ml_model_lgb.py patch; the train/test boundary here is chronological.
    """
    result = {
        "model_type": f"gbdt_{backend}",
        "model_dir": str(model_dir),
        "series": list(series_list),
        "status": "error",
        "per_series": {},
    }
    try:
        import ml_model_lgb  # noqa: F401 - ensure import works

        log.info("Starting gated multi-asset GBDT retrain for %s -> %s",
                 list(series_list), model_dir)
        for series in series_list:
            series_result = _train_eval_lgb_series(
                series=series,
                out_dir=model_dir,
                backend=backend,
                min_samples=min_samples,
                metrics_log=metrics_log,
            )
            result["per_series"][series] = series_result
        result["status"] = "completed"
        log.info("Gated GBDT retrain complete: %s",
                 {s: r.get("status") for s, r in result["per_series"].items()})
        return result
    except Exception as e:
        result["status"] = f"exception:{type(e).__name__}:{e}"
        log.warning("Gated multi-asset GBDT retrain error: %s", e)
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
    """Run one continuous training pass (torch + optional multi-asset GBDT).

    Torch path: OOS-gated promotion (first champion also requires valid OOS).
    LGB path: per-series chronological OOS gate with champion preservation.
    """
    train_torch_iteration(days=days, epochs=epochs, model_dir=out_dir, min_samples=min_samples)
    if include_lgb:
        train_lgb_iteration(model_dir=out_dir, series_list=series_list, min_samples=min_samples)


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
