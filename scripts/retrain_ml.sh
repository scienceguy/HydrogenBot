#!/usr/bin/env bash
# Continuous retrain of HydrogenBot fair-value ML models (paper/shadow artifacts).
#
# Scheduled by superbot-retrain.timer (deploy/). Writes versioned artifacts to
# the canonical ML directory (default: local_data/models) and appends audit
# records to local_data/ml_training_log.jsonl. Cannot place orders.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
    PY=python3
fi
MODEL_DIR="${ML_CANONICAL_MODEL_DIR:-local_data/models}"
LOG="${SUPERBOT_RETRAIN_LOG:-$PWD/local_data/retrain_ml.log}"
mkdir -p "$MODEL_DIR" "$(dirname "$LOG")"
{
    echo "=== $(date -u +%FT%TZ) retrain start (dir=${MODEL_DIR}) ==="
    "$PY" scripts/continuous_ml_trainer.py --once --include-lgb --out-dir "$MODEL_DIR"
    echo "=== $(date -u +%FT%TZ) retrain done ==="
} >>"$LOG" 2>&1
