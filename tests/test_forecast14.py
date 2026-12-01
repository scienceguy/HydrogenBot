"""Forecast entry-point provenance tests."""
import subprocess
import sys
from pathlib import Path


def test_main_refuses_synthetic_forecast_before_engine_or_output(tmp_path):
    output = tmp_path / "forecast.json"
    script = (
        "import forecast14, sys; "
        f"sys.argv=['forecast14.py','--sims','1','--output',{str(output)!r}]; "
        "raise SystemExit(forecast14.main())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode != 0
    assert "real settled orders/books" in proc.stderr
    assert "provenance" in proc.stderr.lower()
    assert proc.stdout == ""
    assert not output.exists()
