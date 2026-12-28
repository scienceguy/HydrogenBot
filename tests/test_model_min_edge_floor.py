"""MODEL_MIN_EDGE_CENTS - the explicit fee-net edge floor (operator directive 2026-12-05).

The floor is evaluated NET of venue fees: signals.py rejects on
`edge < config.MODEL_MIN_EDGE_CENTS` where edge = model.edge_cents(p, ask,
fee) = p*100 - ask - fee. A zero floor therefore admits every fee-breakeven
candidate with no buffer for adverse selection or model-calibration noise,
which is the failure mode the directive closes.
"""

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import config  # noqa: E402
import signals  # noqa: E402

FLOOR = 1.5  # the calibrated default this directive pins


# --- 1. the floor is explicitly loaded as 1.5, never silently 0.0 ------------

@pytest.mark.parametrize("env_file", [".env", ".env.example"])
def test_env_files_carry_the_explicit_floor(env_file):
    """A checkout (and the example) must both state the floor, so no context
    inherits the 0.0 default by omission."""
    path = REPO / env_file
    assert path.exists(), "%s missing" % env_file
    found = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("MODEL_MIN_EDGE_CENTS="):
            found["value"] = float(line.split("=", 1)[1])
    assert found, "MODEL_MIN_EDGE_CENTS not set in %s" % env_file
    assert found["value"] == FLOOR, (
        "%s carries %s, expected %s" % (env_file, found.get("value"), FLOOR))


def test_config_resolves_the_floor_from_the_env(monkeypatch):
    """The value must come through the loader, not just the .env text."""
    monkeypatch.setenv("MODEL_MIN_EDGE_CENTS", str(FLOOR))
    cfg = importlib.reload(config)
    assert cfg.MODEL_MIN_EDGE_CENTS == FLOOR


def test_unit_env_file_pins_the_floor():
    """The unit env file (which WINS over dotenv) must carry the same floor,
    so the running unit cannot resolve a different value than the repo."""
    path = Path("/etc/hydrogenbot/kalshi.env")
    try:
        text = path.read_text()
    except (OSError, PermissionError):
        # root-only (0640): a non-root test run cannot read it, which is
        # exactly why the value is pinned in the repo .env as well.
        pytest.skip("unit env file unreadable for this uid")
    values = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("MODEL_MIN_EDGE_CENTS="):
            values.append(float(line.split("=", 1)[1]))
    assert values == [FLOOR], "unit env carries %s, expected exactly [%s]" % (
        values, FLOOR)


def test_loader_refuses_a_zero_floor_on_a_live_start(monkeypatch, caplog):
    """Governance: <= 0.0 warns in dry-run and is an ERROR otherwise. A live
    start can no longer silently trade a zero adverse-selection buffer."""
    import logging
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.0)
    with caplog.at_level(logging.WARNING, logger="config"):
        config.validate_bands()
    assert any("MODEL_MIN_EDGE_CENTS" in r.getMessage() for r in caplog.records), (
        "dry run must warn on a zero floor")

    monkeypatch.setattr(config, "DRY_RUN", False)
    caplog.clear()
    with pytest.raises(ValueError) as exc:
        config.validate_bands()
    assert "MODEL_MIN_EDGE_CENTS" in str(exc.value), str(exc.value)


# --- 2. candidates below the floor, or negative net of fees, are rejected ----

def _book(yes_bid=70, yes_ask=72, no_bid=28, no_ask=30, **kwargs):
    """A minimal maker-market book (the same shape the maker-signals tests
    use: MarketInfo's real field set from market_finder.py)."""
    from datetime import datetime, timezone
    from market_finder import MarketInfo
    values = dict(
        ticker="KXBTC15M-FLOOR", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=90000.0,
        strike_type="greater", yes_bid=yes_bid, yes_ask=yes_ask,
        no_bid=no_bid, no_ask=no_ask, yes_liquidity=100,
        no_liquidity=100, minutes_left=10.0,
    )
    values.update(kwargs)
    return MarketInfo(**values)


@pytest.fixture
def _maker_env(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 0.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", 15.0)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "STABILITY_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0)
    monkeypatch.setattr(config, "MODEL_TYPE", "gbm")
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.0)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", FLOOR)
    monkeypatch.setattr(signals, "_compute_kl_divergence", lambda market: None)
    return _book()


def _eval_maker(market, floors=FLOOR):
    """Run the repo's own maker evaluation path and return its signals.

    _evaluate_taker_favourite is the single evaluation entry point for both
    modes (it branches on config.AGGRESSIVE_FILL); the maker branch's edge
    gate at signals.py compares edge_cents(prob, price, fee) - adverse_buf
    against config.MODEL_MIN_EDGE_CENTS.
    """
    import binance_feed
    import gates as gates_mod
    orig = gates_mod.spot_for
    gates_mod.spot_for = lambda asset: 90000.0
    # The entry path runs the Coinbase anti-spoof divergence guard (Beta audit
    # item 3): two agreeing venue feeds are the no-spoof case.
    binance_feed._ws_set("BTC", 90000.0, venue="binance")
    binance_feed._ws_set("BTC", 90000.0, venue="coinbase")
    try:
        return signals._evaluate_taker_favourite(
            market, 100.0, 10, bid_hist=signals.BidHistory())
    finally:
        gates_mod.spot_for = orig


def test_maker_rejects_edge_below_the_floor(_maker_env):
    """A candidate whose net-of-fee edge is under the floor must not trade."""
    market = _maker_env
    market.yes_bid, market.yes_ask = 90, 92
    # Keep NO outside the 15-99 favorite/underdog candidate bands so only the
    # favorite reaches the edge floor; minutes_left <=4 disables the separate
    # near-strike pin-risk gate (spot == strike in this fixture).
    market.no_bid, market.no_ask = 4, 6
    market.minutes_left = 3.0
    out = _eval_maker(market)
    traded = [s for s in out if s.is_trade]
    assert not traded, "a %.1fc-floor run admitted a sub-floor signal" % FLOOR
    assert any("below min" in s.reason for s in out), [s.reason for s in out]


def test_floor_rejects_when_net_goes_negative(_maker_env):
    """The fee-inclusive breakeven is the floor's boundary: a candidate whose
    edge is negative after fees is rejected at ANY floor >= 0."""
    market = _maker_env
    market.yes_bid, market.yes_ask = 97, 99
    out = _eval_maker(market)
    assert not [s for s in out if s.is_trade]


def test_edge_cents_is_fee_net():
    """The unit under test: edge subtracts the fee, so the floor is a buffer
    on top of the fee breakeven and not a gross-price threshold."""
    import model
    assert model.edge_cents(0.80, 70, 1.5) == pytest.approx(8.5)
    assert model.edge_cents(0.70, 70, 1.5) == pytest.approx(-1.5)
    assert model.edge_cents(0.70, 70, 0.0) == pytest.approx(0.0)


# --- 3. the replay fixture's calibrated candidates are still admitted ----

def _replay_admitted():
    """The sweep harness's own admission rule on the recorded gates tape:
    rows whose NET-of-fee edge clears the floor. Returns (n, rows)."""
    tape = Path(os.environ.get(
        "HYDROGEN_GATES_TAPE",
        "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"))
    if not tape.exists():
        pytest.skip("gates tape not present on this host")
    rows = []
    for line in tape.read_text().splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("net_ev") is None:
            continue
        rows.append(row)
    admitted = [r for r in rows if (r["net_ev"] * 100.0) >= FLOOR - 1e-9]
    return len(rows), admitted


def test_replay_fixture_candidates_clear_the_floor():
    """The directive's 17->19 replay baseline: at the 1.5c floor the recorded
    tape still admits calibrated candidates (the sweep measured 18 of ~251),
    and every admitted row's edge is net-positive."""
    total, admitted = _replay_admitted()
    assert total > 0
    assert admitted, "the 1.5c floor admitted nothing from the replay tape"
    for row in admitted:
        assert row["net_ev"] >= 0.0, "admitted a negative-net-EV candidate"
    # The floor must not be so tight that it empties the tape.
    assert len(admitted) >= 5, (
        "only %d of %d rows admitted at the %.1fc floor"
        % (len(admitted), total, FLOOR))


def test_sweep_tool_runs_and_reports_the_floor():
    """The harness that produced the sweep must stay runnable."""
    tool = REPO / "tools" / "edge_floor_sweep.py"
    assert tool.exists()
    out = subprocess.run(
        [sys.executable, str(tool), "--thresholds", "0,1.5,3"],
        capture_output=True, text=True, timeout=300, cwd=str(REPO))
    if out.returncode == 2 and "not found" in out.stdout:
        pytest.skip("gates tape not present on this host")
    assert out.returncode == 0, out.stderr[-400:]
    data = json.loads(out.stdout)
    assert data["ok"] is True
    floors = {s["threshold_c"]: s["admitted"] for s in data["sweep"]}
    assert floors.get(1.5) is not None, floors
    # A floor above every candidate empties the set: the tape's best edge
    # bounds the useful floor.
    assert floors[1.5] >= floors[3.0], floors