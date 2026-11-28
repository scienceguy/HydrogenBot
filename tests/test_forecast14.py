"""Forecast entry-point provenance tests."""
import sys
import types

# The forecast gate does not need the optional ML dependency.
ml_stub = types.ModuleType("ml_model_lgb")
ml_stub.MLFairValueLGB = object
ml_stub.load_model_if_exists = lambda _path: None
sys.modules.setdefault("ml_model_lgb", ml_stub)

import forecast14


def test_main_refuses_synthetic_forecast_before_engine_or_output(
        monkeypatch, tmp_path, capsys):
    output = tmp_path / "forecast.json"
    monkeypatch.setattr(
        "sys.argv",
        ["forecast14.py", "--sims", "1", "--output", str(output)],
    )

    def fail_if_constructed(_config):
        raise AssertionError("ForecastEngine must not be constructed")

    monkeypatch.setattr(forecast14, "ForecastEngine", fail_if_constructed)
    rc = forecast14.main()
    captured = capsys.readouterr()

    assert rc != 0
    assert "real settled orders/books" in captured.err
    assert "provenance" in captured.err.lower()
    assert captured.out == ""
    assert not output.exists()
