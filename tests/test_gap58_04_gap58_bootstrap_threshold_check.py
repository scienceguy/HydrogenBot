"""GAP58-04: scripts/bootstrap_threshold_check.py - bootstrap threshold coverage.

Contract (from the module source):
- read_live_balance(): float(config.DEMO_BALANCE_DOLLARS) when truthy, else
  None; never raises (unreadable -> 0.0 -> None).
- main(argv): --balance float default None.
    balance None -> read_live_balance(); source "live config read".
    balance given -> source "--balance flag".
    balance None -> print {"ok": None, "status": "UNKNOWN", "threshold",
      "detail": "no live balance readable from this context"}; return 0.
    else covered = balance < threshold (STRICTLY less; equal -> not covered).
    regime = "bootstrap" if covered else "percentage".
    margin = threshold - balance (round 4).
    margin_pct = round(margin / balance * 100, 2) if balance else None.
    exit 0 if covered else 2.
    NOT_COVERED -> adds action RE-pin text.
    threshold = config.BOOTSTRAP_BALANCE_THRESHOLD.
- Note: balance 0.0 is falsy -> margin_pct None; covered True when threshold > 0.
- Non-finite balance (NaN/inf) yields covered False and non-standard JSON
  tokens (NaN/Infinity) - pinned as a finding.

fixtures: monkeypatched config module attributes (read_live_balance/main do
`import config` inside, so the real module object is patched); stdout capture.
Pure. No keys/network. DRY only.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import config  # noqa: E402  (read_live_balance/main import this same module)

_SPEC = importlib.util.spec_from_file_location(
    "btc", Path("/opt/HydrogenBot/scripts/bootstrap_threshold_check.py"),
)
btc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(btc)


def _run(monkeypatch, *argv, **cfg):
    # cfg: threshold=..., demo=...
    if "threshold" in cfg:
        monkeypatch.setattr(config, "BOOTSTRAP_BALANCE_THRESHOLD", cfg["threshold"])
    if "demo" in cfg:
        monkeypatch.setattr(config, "DEMO_BALANCE_DOLLARS", cfg["demo"],
                            raising=False)
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    rc = btc.main(list(argv))
    return rc, buf.getvalue(), json.loads(buf.getvalue())


# ---------------------------------------------------------------------------
# read_live_balance
# ---------------------------------------------------------------------------

class TestReadLiveBalance:
    def test_returns_float_when_truthy(self, monkeypatch):
        monkeypatch.setattr(config, "DEMO_BALANCE_DOLLARS", "12.96", raising=False)
        assert btc.read_live_balance() == 12.96

    def test_returns_none_for_zero(self, monkeypatch):
        monkeypatch.setattr(config, "DEMO_BALANCE_DOLLARS", 0, raising=False)
        assert btc.read_live_balance() is None

    def test_returns_none_when_unset(self, monkeypatch):
        monkeypatch.delattr(config, "DEMO_BALANCE_DOLLARS", raising=False)
        assert btc.read_live_balance() is None

    def test_returns_none_on_non_numeric(self, monkeypatch):
        monkeypatch.setattr(config, "DEMO_BALANCE_DOLLARS", "not-a-number",
                            raising=False)
        assert btc.read_live_balance() is None

    def test_never_raises_on_broken_config(self, monkeypatch):
        # read_live_balance does `import config` inside, so patch sys.modules
        class Broken:
            def __getattr__(self, name):
                raise RuntimeError("boom")
        monkeypatch.setitem(sys.modules, "config", Broken())
        assert btc.read_live_balance() is None

    def test_negative_balance_is_returned(self, monkeypatch):
        # truthy negative -> returned as-is (quirk, pinned not endorsed)
        monkeypatch.setattr(config, "DEMO_BALANCE_DOLLARS", -5, raising=False)
        assert btc.read_live_balance() == -5.0

    def test_repo_config_has_no_demo_balance_key(self):
        # GAP: config.py defines BOOTSTRAP_BALANCE_THRESHOLD but no
        # DEMO_BALANCE_DOLLARS, so the live read yields UNKNOWN unless
        # something else injects the attribute.
        if hasattr(config, "DEMO_BALANCE_DOLLARS"):
            pytest.skip("attribute present in this checkout")
        assert btc.read_live_balance() is None


# ---------------------------------------------------------------------------
# main: covered / not covered / unknown
# ---------------------------------------------------------------------------

class TestMain:
    def test_covered_below_threshold_exit_0(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "5.0", threshold=10.0)
        assert rc == 0
        assert data["ok"] is True
        assert data["status"] == "COVERED"
        assert data["balance"] == 5.0
        assert data["threshold"] == 10.0
        assert data["regime"] == "bootstrap"
        assert data["margin"] == 5.0
        assert data["margin_pct"] == 100.0
        assert data["source"] == "--balance flag"
        assert "action" not in data

    def test_equal_balance_is_not_covered(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "10.0", threshold=10.0)
        assert rc == 2
        assert data["ok"] is False
        assert data["status"] == "NOT_COVERED"
        assert data["regime"] == "percentage"
        assert data["margin"] == 0.0

    def test_above_threshold_not_covered_with_action(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "12.55", threshold=10.0)
        assert rc == 2
        assert data["ok"] is False
        assert data["status"] == "NOT_COVERED"
        assert data["regime"] == "percentage"
        assert data["margin"] == -2.55
        assert data["action"].startswith("BOOTSTRAP DISENGAGED")
        assert "12.55" in data["action"] and "10.00" in data["action"]

    def test_unknown_when_no_balance_readable_exit_0(self, monkeypatch):
        rc, out, data = _run(monkeypatch, demo=0, threshold=10.0)
        assert rc == 0
        assert data["ok"] is None
        assert data["status"] == "UNKNOWN"
        assert data["threshold"] == 10.0
        assert "detail" in data and "no live balance" in data["detail"]

    def test_live_read_path_used_when_no_balance_flag(self, monkeypatch):
        rc, out, data = _run(monkeypatch, threshold=20.0, demo=5.0)
        assert rc == 0
        assert data["source"] == "live config read"
        assert data["balance"] == 5.0
        assert data["status"] == "COVERED"
        assert data["regime"] == "bootstrap"

    def test_margin_rounded_to_4_decimals(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "12.345678", threshold=10.0)
        assert rc == 2
        assert data["margin"] == round(10.0 - 12.345678, 4)
        assert data["margin_pct"] == round(
            (10.0 - 12.345678) / 12.345678 * 100.0, 2)

    def test_zero_balance_margin_pct_none(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "0.0", threshold=5.0)
        assert rc == 0
        assert data["status"] == "COVERED"
        assert data["margin_pct"] is None
        assert data["margin"] == 5.0

    def test_threshold_from_config(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "5.0", threshold=3.0)
        assert rc == 2  # 5 >= 3
        assert data["threshold"] == 3.0

    def test_output_is_indented_json(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "1.0", threshold=5.0)
        assert "  " in out
        assert out.strip().startswith("{")

    def test_nan_balance_not_covered_exit_2(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "nan", threshold=5.0)
        assert rc == 2
        # Python json.loads accepts NaN by default (non-standard token)
        assert data["ok"] is False
        assert "NaN" in out

    def test_inf_balance_not_covered_exit_2(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "inf", threshold=5.0)
        assert rc == 2
        assert data["ok"] is False
        assert "Infinity" in out


# ---------------------------------------------------------------------------
# main exit code only
# ---------------------------------------------------------------------------

class TestMainExitCode:
    def test_covered_exit_0(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "1.0", threshold=5.0)
        assert rc == 0

    def test_not_covered_exit_2(self, monkeypatch):
        rc, out, data = _run(monkeypatch, "--balance", "10.0", threshold=5.0)
        assert rc == 2

    def test_unknown_exit_0(self, monkeypatch):
        rc, out, data = _run(monkeypatch, demo=0)
        assert rc == 0