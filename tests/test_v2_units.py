"""Service-unit verification, isolation, and shutdown contracts."""

import configparser
import re
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parent.parent
DEPLOY = REPO / "deploy"
UNITS = ["hydrogenbot-kalshi-dry.service", "hydrogenbot-poly-us-dry.service"]
RUNBOOK_UNITS = ["poly-us-dry.service", "superbot-dry.service", "superbot.service"]


def _unit(name: str) -> configparser.ConfigParser:
    path = DEPLOY / name
    assert path.exists(), f"{path} missing"
    # systemd allows repeated Environment= lines; configparser rejects them
    # in strict mode.
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.read(path)
    return parser


def _after_wants(parser):
    after = parser["Unit"].get("After", "").split()
    wants = parser["Unit"].get("Wants", "").split()
    return set(after), set(wants)


@pytest.mark.skipif(shutil.which("systemd-analyze") is None,
                    reason="systemd-analyze not installed")
@pytest.mark.parametrize("unit", UNITS)
def test_systemd_analyze_verify(unit):
    r = subprocess.run(["systemd-analyze", "verify", str(DEPLOY / unit)],
                       capture_output=True, text=True, timeout=60)
    # The release venv path is absent outside a deployed host.
    ours = [ln for ln in (r.stdout + r.stderr).splitlines()
            if unit in ln and "not executable" not in ln]
    assert ours == [], f"systemd-analyze flagged {unit}: {ours}"


@pytest.mark.parametrize("unit", UNITS)
def test_trader_units_do_not_order_after_n8n(unit):
    after, wants = _after_wants(_unit(unit))
    assert "n8n.service" not in after
    assert "n8n.service" not in wants


@pytest.mark.parametrize("directive,expected", [
    ("NoNewPrivileges", "true"),
    ("ProtectSystem", "strict"),
    ("PrivateTmp", "true"),
    ("LimitNOFILE", "65536"),
    # MemoryMax=1G ships to match the live /etc units (Gamma 2026-12-05):
    # a reinstall from this repo must reproduce the running cap, not drop it.
    ("MemoryMax", "1G"),
    ("TimeoutStopSec", "90"),
])
def test_hardening_parity(directive, expected):
    values = {u: _unit(u)["Service"].get(directive) for u in UNITS}
    assert values == {u: expected for u in UNITS}


def test_working_directory_under_hydrogenbot_root():
    for unit in UNITS:
        wd = _unit(unit)["Service"].get("WorkingDirectory")
        assert wd == "/tmp/opencode/HydrogenBot"


def test_every_trader_unit_uses_strict_protection():
    for unit in UNITS:
        parsed = _unit(unit)
        service = parsed["Service"]
        assert service.get("ProtectSystem") == "strict"
        assert service.get("NoNewPrivileges") == "true"
        assert service.get("PrivateTmp") == "true"
        assert int(service.get("LimitNOFILE")) >= 65536
        assert service.get("Restart") == "on-failure"
        assert int(parsed["Unit"].get("StartLimitBurst")) <= 10
        assert int(parsed["Unit"].get("StartLimitIntervalSec")) >= 60


def test_writable_paths_cover_state_and_palace():
    for unit in UNITS:
        writable = _unit(unit)["Service"].get("ReadWritePaths", "").split()
        assert "/var/lib/hydrogenbot" in writable
        assert "/var/lib/superbot/mempalace" in writable
        assert all(not path.lstrip("-").startswith("/opt/superbot")
                   for path in writable)
        assert "n8n.service" not in _unit(unit)["Unit"].get("After", "")


def test_trader_units_stay_simple_without_watchdog():
    for unit in UNITS:
        service = _unit(unit)["Service"]
        assert service.get("Type") == "simple"
        assert not service.get("WatchdogSec")


def test_only_dry_units_are_shipped():
    for unit in UNITS:
        raw = (DEPLOY / unit).read_text()
        service = _unit(unit)["Service"]
        assert "Environment=DRY_RUN=true" in raw
        assert "Environment=DRY_RUN=false" not in raw
        assert "--dry" in service.get("ExecStart")
        assert "--live" not in service.get("ExecStart")
    assert not (DEPLOY / "superbot.service").exists()


def test_no_unit_ships_the_live_confirmation():
    """The second live-trading key is operator-owned, outside git."""
    for path in sorted(DEPLOY.rglob("*")):
        if not path.is_file():
            continue
        directive_lines = [
            ln for ln in path.read_text(errors="replace").splitlines()
            if not ln.lstrip().startswith("#")]
        assert not any("CONFIRM_LIVE=true" in ln for ln in directive_lines), \
            f"{path.name} ships the live confirmation; use the drop-in instead"
    runbook = (REPO / "docs" / "vps-runbook.md").read_text()
    assert "live-confirm.conf" in runbook


def test_runbook_lists_every_unit_and_n8n():
    text = (REPO / "docs" / "vps-runbook.md").read_text()
    for unit in RUNBOOK_UNITS + ["n8n.service"]:
        assert unit in text
    assert re.search(r"\*:5678", text), "runbook must state n8n's bind address"
    for user in ("polybot", "ubuntu"):
        assert user in text
    for needle in ("ReadWritePaths", "TimeoutStopSec", "LimitNOFILE",
                   "reported_state", "graceful shutdown"):
        assert needle.lower() in text.lower()


pytest.importorskip("polymarket_us")

import poly_us_trader  # noqa: E402


@pytest.fixture
def live_trader(tmp_path):
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    with patch("poly_us_trader.STATE_FILE", state_file), \
         patch("poly_us_trader.LEDGER_FILE", ledger_file):
        yield poly_us_trader.PolyUSPaperTrader(
            initial_cash=35.0, reset=True, live_mode=True)


def _open_orders():
    return [{"id": "oid-1", "marketSlug": "mkt-a", "price": "0.90"},
            {"id": "oid-2", "marketSlug": "mkt-b", "price": "0.91"}]


def test_shutdown_cancels_resting_orders_and_flushes(live_trader):
    order = []
    t0 = time.monotonic()
    with patch("polymarket_us_client.get_open_orders",
               side_effect=lambda: (order.append("list"), _open_orders())[1]), \
         patch("polymarket_us_client.cancel_order",
               side_effect=lambda oid, slug: (order.append(f"cancel:{oid}"), True)[1]), \
         patch("poly_us_trader.emit_event"):
        cancelled = live_trader.cancel_all_resting_orders(reason="shutdown")
    assert cancelled == 2
    assert order == ["list", "cancel:oid-1", "cancel:oid-2"]
    live_trader._append_ledger({"event": "open", "slug": "mkt-a", "side": "yes"})
    assert live_trader.flush_ledger(timeout=5.0) is True
    assert '"event": "open"' in live_trader.ledger_file.read_text()
    assert time.monotonic() - t0 < 10.0


def test_paper_mode_cancels_nothing(tmp_path):
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    with patch("poly_us_trader.STATE_FILE", state_file), \
         patch("poly_us_trader.LEDGER_FILE", ledger_file), \
         patch("polymarket_us_client.get_open_orders") as list_mock:
        trader = poly_us_trader.PolyUSPaperTrader(initial_cash=35.0, reset=True)
        assert trader.cancel_all_resting_orders(reason="shutdown") == 0
        list_mock.assert_not_called()


def test_kalshi_shutdown_hook_is_live_gated_and_present():
    """trader.py's shutdown cancel block is inline in main(); pin its contract."""
    src = (REPO / "trader.py").read_text()
    pin = src.find("Shutdown cancel: resting order")
    assert pin != -1
    guard = src.rfind("if not config.DRY_RUN:", 0, pin)
    assert guard != -1, "shutdown cancel must be gated on the live env"
    assert "client.get_orders" in src[guard:pin]
