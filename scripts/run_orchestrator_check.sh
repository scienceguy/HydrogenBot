#!/usr/bin/env bash
set -euo pipefail

echo "[1/4] Running pytest suite..."
pytest -q tests/test_dual_favorite_maker.py

echo "[2/4] Generating sample L2 Parquet fixture & running --dry-run walk-forward sweep..."
python3 -c 'from tools.parquet_event_loader import write_sample_l2_parquet; write_sample_l2_parquet("artifacts/sample_l2.parquet", n_markets=60, ticks_per_market=30)'
python3 -m tools.sweep_harness --dry-run --parquet-glob "artifacts/sample_l2.parquet" --output "artifacts/sweep_best_configs.json"

echo "[3/4] Validating exported JSON schema & drawdown ceiling..."
python3 - <<'PY'
import json
from pathlib import Path

data = json.loads(Path("artifacts/sweep_best_configs.json").read_text())
for venue in ("kalshi", "polymarket_us"):
    assert venue in data, f"Missing venue {venue}"
    row = data[venue]
    if row.get("no_valid_config"):
        raise SystemExit(
            f"{venue}: no config met the OOS risk gate "
            f"(dd<=8.0%, trades>=10). Best candidate: "
            f"{row.get('best_candidate', row.get('reason'))}"
        )
    assert row["oos_worst_dd_pct"] <= 8.0, f"{venue} exceeded 8.0% drawdown cap: {row}"
print("Schema & drawdown verification PASSED:", json.dumps(data, indent=2))
PY

echo "[4/4] All HydrogenBot Orchestrator checks passed cleanly."
