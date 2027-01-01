"""GAP57-04: tools/series_liquidity_risk.py - series liquidity risk budget.

Contract (from the module source):
- _load_state(path): {} on FileNotFoundError or bad JSON.
- _load_correlated_reservations(db_path): [] when the DB is missing; reads
  correlated_reservations (9 columns) into dicts; ANY exception -> [] (silent).
- _detect_vol_spike(state): sigma from ladder_funnel.sigma (default 0.8, also
  when ladder_funnel is not a dict); base 0.80; is_spike = ratio > 1.25 (strict);
  scale = min(ratio, 2.0).
- compute_liquidity_risk(state_path, db_path):
    bankroll = state["start_balance"] default 10000.0 (NOT current balance)
    positions + resting_orders grouped by upper symbol BTC/ETH and end_date
      (or "unknown"), summing cost (float(value or 0)); other symbols ignored
    non-released reservations with asset BTC/ETH added to the "unknown" window
    overlap_windows = sorted(intersection of the two expiry keys)
    overlap_exposure = sum of btc+eth per overlapping window
    correlated_exposure = overlap_exposure * 0.85
    vol spike halves the cap pct (0.15 -> 0.075); cap = bankroll * pct
    cap_exceeded = correlated_exposure > cap (strict)
    series_detail: sorted union windows, btc/eth/total rounded 4, overlapping flag
    btc_total/eth_total/overlap/correlated/bankroll/cap/vol_scale rounded 4
- main: --json prints asdict JSON; else human report; exit 1 iff cap_exceeded.

fixtures: tmp JSON state + tmp SQLite with the reservations table; pure math.
No network/keys, no live DB. DRY only.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

_SPEC = importlib.util.spec_from_file_location(
    "slr", Path("/opt/HydrogenBot/tools/series_liquidity_risk.py"),
)
slr = importlib.util.module_from_spec(_SPEC)
sys.modules["slr"] = slr  # dataclasses resolve cls.__module__ from sys.modules
_SPEC.loader.exec_module(slr)


def _write_state(tmp: Path, positions=None, resting=None, start_balance=10000.0,
                 sigma=None, ladder=None):
    state = {
        "start_balance": start_balance,
        "positions": list(positions or []),
        "resting_orders": list(resting or []),
    }
    if sigma is not None:
        state["ladder_funnel"] = {"sigma": sigma}
    elif ladder is not None:
        state["ladder_funnel"] = ladder
    p = tmp / "state.json"
    p.write_text(json.dumps(state), encoding="utf-8")
    return p


def _write_db(tmp: Path, rows):
    p = tmp / "exposure.db"
    if p.exists():
        p.unlink()
    conn = sqlite3.connect(str(p))
    conn.execute(
        "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
        "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
        "released_at TEXT)")
    conn.executemany(
        "INSERT INTO correlated_reservations VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return p


def _pos(symbol, cost, end="2026-01-01T00:00:00Z"):
    return {"symbol": symbol, "cost": cost, "end_date": end}


def _res(order_id, asset, dollars, status="confirmed"):
    return (order_id, "poly_us", "dry", asset, dollars, status, None, None, None)


def _compute(tmp, **kwargs):
    state = _write_state(tmp, **{k: v for k, v in kwargs.items()
                                if k in ("positions", "resting", "start_balance",
                                         "sigma", "ladder")})
    db = _write_db(tmp, kwargs.get("reservations", []))
    return slr.compute_liquidity_risk(state, db)


# ---------------------------------------------------------------------------
# _detect_vol_spike
# ---------------------------------------------------------------------------

class TestDetectVolSpike:
    def test_base_vol_no_spike_scale_one(self):
        assert slr._detect_vol_spike({}) == (False, 1.0)

    def test_exactly_threshold_ratio_is_not_a_spike(self):
        # sigma 1.0 -> ratio 1.25, not > 1.25
        assert slr._detect_vol_spike({"ladder_funnel": {"sigma": 1.0}}) == (False, 1.25)

    def test_just_above_threshold_is_spike(self):
        is_spike, scale = slr._detect_vol_spike({"ladder_funnel": {"sigma": 1.01}})
        assert is_spike is True
        assert scale == pytest.approx(1.01 / 0.80)

    def test_scale_capped_at_two(self):
        is_spike, scale = slr._detect_vol_spike({"ladder_funnel": {"sigma": 5.0}})
        assert is_spike is True
        assert scale == 2.0

    def test_missing_ladder_defaults_to_base(self):
        assert slr._detect_vol_spike({"ladder_funnel": {}}) == (False, 1.0)

    def test_ladder_not_dict_defaults_to_base(self):
        assert slr._detect_vol_spike({"ladder_funnel": ["x"]}) == (False, 1.0)

    def test_zero_sigma_yields_zero_scale(self):
        # quirk: sigma 0 -> ratio 0, not a spike, but scale 0.0
        assert slr._detect_vol_spike({"ladder_funnel": {"sigma": 0}}) == (False, 0.0)


# ---------------------------------------------------------------------------
# loaders
# ---------------------------------------------------------------------------

class TestLoaders:
    def test_load_state_missing_returns_empty(self, tmp_path):
        assert slr._load_state(tmp_path / "nope.json") == {}

    def test_load_state_bad_json_returns_empty(self, tmp_path):
        p = tmp_path / "state.json"
        p.write_text("{not json", encoding="utf-8")
        assert slr._load_state(p) == {}

    def test_load_state_valid(self, tmp_path):
        p = tmp_path / "state.json"
        p.write_text('{"start_balance": 5}', encoding="utf-8")
        assert slr._load_state(p) == {"start_balance": 5}

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): a state document that is valid JSON but not an object "
        "(e.g. [1, 2, 3]) is returned by _load_state and then crashes "
        "compute_liquidity_risk with AttributeError on .get instead of being "
        "treated as an empty state. If this XPASSes the non-dict guard is "
        "added and the assertion becomes the contract."))
    def test_non_dict_state_json_does_not_crash(self, tmp_path):
        p = tmp_path / "state.json"
        p.write_text("[1, 2, 3]", encoding="utf-8")
        b = slr.compute_liquidity_risk(p, tmp_path / "nope.db")
        assert b.btc_total == 0.0 and b.eth_total == 0.0

    def test_reservations_missing_db_returns_empty(self, tmp_path):
        assert slr._load_correlated_reservations(tmp_path / "nope.db") == []

    def test_reservations_missing_table_returns_empty(self, tmp_path):
        p = tmp_path / "empty.db"
        conn = sqlite3.connect(str(p))
        conn.execute("CREATE TABLE other (x INTEGER)")
        conn.commit()
        conn.close()
        # silent failure: a missing table yields [] not an error
        assert slr._load_correlated_reservations(p) == []

    def test_reservations_malformed_db_file_returns_empty(self, tmp_path):
        # a non-sqlite file must be swallowed silently (any exception -> [])
        p = tmp_path / "bad.db"
        p.write_text("this is not a sqlite database", encoding="utf-8")
        assert slr._load_correlated_reservations(p) == []

    def test_reservations_rows_mapped(self, tmp_path):
        p = _write_db(tmp_path, [_res("O1", "BTC", 12.5), _res("O2", "ETH", 3.0)])
        rows = slr._load_correlated_reservations(p)
        assert len(rows) == 2
        assert rows[0]["order_id"] == "O1"
        assert rows[0]["asset"] == "BTC"
        assert rows[0]["dollars"] == 12.5
        assert rows[0]["status"] == "confirmed"
        assert rows[1]["asset"] == "ETH"


# ---------------------------------------------------------------------------
# compute_liquidity_risk
# ---------------------------------------------------------------------------

class TestCompute:
    def test_empty_state_zero_exposure(self, tmp_path):
        b = _compute(tmp_path)
        assert b.btc_total == 0.0 and b.eth_total == 0.0
        assert b.overlap_windows == [] and b.overlap_exposure == 0.0
        assert b.correlated_exposure == 0.0
        assert b.cap_dollars == 1500.0  # 10000 * 0.15
        assert b.cap_exceeded is False
        assert b.series_detail == []
        assert b.vol_spike_detected is False and b.vol_scale == 1.0
        assert b.bankroll == 10000.0

    def test_default_bankroll_when_start_balance_missing(self, tmp_path):
        p = tmp_path / "state.json"
        p.write_text('{"positions": []}', encoding="utf-8")
        b = slr.compute_liquidity_risk(p, tmp_path / "nope.db")
        assert b.bankroll == 10000.0
        assert b.cap_dollars == 1500.0

    def test_start_balance_is_not_current_balance(self, tmp_path):
        # GAP: bankroll uses start_balance, so a deposit is invisible to the cap
        p = tmp_path / "state.json"
        p.write_text(json.dumps({"start_balance": 100.0, "balance": 5000.0,
                                "positions": []}), encoding="utf-8")
        b2 = slr.compute_liquidity_risk(p, tmp_path / "nope.db")
        assert b2.bankroll == 100.0
        assert b2.cap_dollars == 15.0

    def test_btc_and_eth_same_window_overlap(self, tmp_path):
        b = _compute(tmp_path, positions=[
            _pos("BTC", 100.0, "W1"), _pos("ETH", 50.0, "W1")])
        assert b.btc_total == 100.0 and b.eth_total == 50.0
        assert b.overlap_windows == ["W1"]
        assert b.overlap_exposure == 150.0
        assert b.correlated_exposure == pytest.approx(127.5)
        assert b.cap_exceeded is False  # 127.5 < 1500

    def test_btc_only_no_overlap(self, tmp_path):
        b = _compute(tmp_path, positions=[_pos("BTC", 1000.0, "W1")])
        assert b.overlap_windows == []
        assert b.correlated_exposure == 0.0
        assert b.cap_exceeded is False

    def test_different_windows_not_overlap(self, tmp_path):
        b = _compute(tmp_path, positions=[
            _pos("BTC", 100.0, "W1"), _pos("ETH", 100.0, "W2")])
        assert b.overlap_windows == []
        assert b.correlated_exposure == 0.0

    def test_cap_exceeded_when_greater(self, tmp_path):
        # large exceedance (not the boundary); the strict > boundary is
        # covered by the just-below/just-above tests below
        b = _compute(tmp_path, start_balance=1000.0, positions=[
            _pos("BTC", 1000.0, "W1"), _pos("ETH", 1000.0, "W1")])
        # overlap 2000 * 0.85 = 1700; cap 150 -> exceeded
        assert b.correlated_exposure == 1700.0
        assert b.cap_dollars == 150.0
        assert b.cap_exceeded is True

    def test_cap_just_below_boundary_not_exceeded(self, tmp_path):
        # correlated just under the 1500 cap -> not exceeded
        b = _compute(tmp_path, start_balance=10000.0, positions=[
            _pos("BTC", 1000.0, "W1"), _pos("ETH", 764.70, "W1")])
        assert b.correlated_exposure < 1500.0
        assert b.cap_exceeded is False

    def test_cap_just_above_boundary_exceeded(self, tmp_path):
        b = _compute(tmp_path, start_balance=10000.0, positions=[
            _pos("BTC", 1000.0, "W1"), _pos("ETH", 764.71, "W1")])
        assert b.correlated_exposure > 1500.0
        assert b.cap_exceeded is True

    def test_resting_orders_counted(self, tmp_path):
        b = _compute(tmp_path, resting=[_pos("BTC", 40.0, "W1")],
                     positions=[_pos("ETH", 60.0, "W1")])
        assert b.btc_total == 40.0 and b.eth_total == 60.0
        assert b.overlap_exposure == 100.0
        assert b.correlated_exposure == pytest.approx(85.0)

    def test_other_symbols_ignored(self, tmp_path):
        b = _compute(tmp_path, positions=[
            _pos("BTC", 100.0, "W1"), _pos("SOL", 9999.0, "W1"),
            _pos("ETH", 50.0, "W1")])
        assert b.btc_total == 100.0 and b.eth_total == 50.0
        assert b.overlap_exposure == 150.0

    def test_non_numeric_cost_treated_as_zero(self, tmp_path):
        b = _compute(tmp_path, positions=[
            {"symbol": "BTC", "cost": None, "end_date": "W1"},
            {"symbol": "ETH", "cost": "0", "end_date": "W1"}])
        assert b.btc_total == 0.0 and b.eth_total == 0.0

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): a non-numeric cost string such as 'abc' raises "
        "ValueError from float(cost) and crashes compute_liquidity_risk, "
        "although the neighbouring test's name says non-numeric costs are "
        "treated as zero. If this XPASSes the cost coercion is hardened and "
        "the assertion becomes the contract."))
    def test_non_numeric_cost_string_is_zero(self, tmp_path):
        b = _compute(tmp_path, positions=[
            {"symbol": "BTC", "cost": "abc", "end_date": "W1"}])
        assert b.btc_total == 0.0

    def test_lowercase_and_mixed_case_symbols_aggregated(self, tmp_path):
        b = _compute(tmp_path, positions=[
            _pos("btc", 10.0, "W1"), _pos("Eth", 20.0, "W1")])
        assert b.btc_total == 10.0 and b.eth_total == 20.0
        assert b.overlap_windows == ["W1"]
        assert b.correlated_exposure == pytest.approx(25.5)

    def test_missing_end_date_becomes_unknown(self, tmp_path):
        b = _compute(tmp_path, positions=[{"symbol": "BTC", "cost": 10.0}])
        assert b.series_detail[0]["expiry_window"] == "unknown"
        assert b.series_detail[0]["btc_cost"] == 10.0

    def test_reservations_add_to_unknown_window_not_real_overlap(self, tmp_path):
        # GAP: reservations are always keyed "unknown", so they never overlap a
        # real expiry window and never add to that window's correlated exposure
        db = _write_db(tmp_path, [_res("R1", "BTC", 500.0), _res("R2", "ETH", 200.0)])
        p = _write_state(tmp_path, positions=[_pos("BTC", 10.0, "W1"),
                                             _pos("ETH", 10.0, "W1")])
        b = slr.compute_liquidity_risk(p, db)
        assert b.btc_total == 510.0 and b.eth_total == 210.0  # reservations included
        assert b.overlap_windows == ["W1", "unknown"]
        assert b.overlap_exposure == 720.0  # W1 20 + unknown 700
        assert b.correlated_exposure == pytest.approx(612.0)

    def test_released_reservations_excluded(self, tmp_path):
        db = _write_db(tmp_path, [_res("R1", "BTC", 500.0, status="released")])
        p = _write_state(tmp_path, positions=[])
        b = slr.compute_liquidity_risk(p, db)
        assert b.btc_total == 0.0
        assert b.overlap_windows == []

    def test_non_btc_eth_reservation_ignored(self, tmp_path):
        db = _write_db(tmp_path, [_res("R1", "SOL", 999.0)])
        p = _write_state(tmp_path, positions=[])
        b = slr.compute_liquidity_risk(p, db)
        assert b.btc_total == 0.0 and b.eth_total == 0.0

    def test_vol_spike_halves_cap(self, tmp_path):
        b = _compute(tmp_path, start_balance=10000.0, sigma=1.3,
                     positions=[_pos("BTC", 100.0, "W1"), _pos("ETH", 100.0, "W1")])
        assert b.vol_spike_detected is True
        assert b.vol_scale == pytest.approx(1.3 / 0.8)
        assert b.cap_dollars == pytest.approx(750.0)  # 10000 * 0.075
        assert b.cap_exceeded is False  # 170 < 750

    def test_vol_spike_can_trigger_cap_exceeded(self, tmp_path):
        b = _compute(tmp_path, start_balance=1000.0, sigma=2.0,
                     positions=[_pos("BTC", 1000.0, "W1"),
                                _pos("ETH", 1000.0, "W1")])
        assert b.cap_dollars == pytest.approx(75.0)  # 1000 * 0.075
        assert b.correlated_exposure == 1700.0
        assert b.cap_exceeded is True

    def test_series_detail_sorted_fields_and_overlap_flag(self, tmp_path):
        b = _compute(tmp_path, positions=[
            _pos("ETH", 20.0, "W2"), _pos("BTC", 10.0, "W1"),
            _pos("BTC", 30.0, "W2")])
        assert [d["expiry_window"] for d in b.series_detail] == ["W1", "W2"]
        w1, w2 = b.series_detail
        assert w1 == {"expiry_window": "W1", "btc_cost": 10.0, "eth_cost": 0.0,
                      "total": 10.0, "overlapping": False}
        assert w2 == {"expiry_window": "W2", "btc_cost": 30.0, "eth_cost": 20.0,
                      "total": 50.0, "overlapping": True}
        assert b.overlap_windows == ["W2"]
        assert b.overlap_exposure == 50.0

    def test_rounding_to_4_decimals(self, tmp_path):
        b = _compute(tmp_path, positions=[
            _pos("BTC", 0.1 + 0.2, "W1"), _pos("ETH", 1.0 / 3.0, "W1")])
        assert b.btc_total == round(0.1 + 0.2, 4)
        assert b.eth_total == round(1.0 / 3.0, 4)
        assert b.correlated_exposure == round(b.overlap_exposure * 0.85, 4)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

class TestMain:
    def _run_main(self, monkeypatch, tmp_path, *argv):
        state = _write_state(tmp_path, positions=[_pos("BTC", 10.0, "W1"),
                                                _pos("ETH", 10.0, "W1")])
        monkeypatch.setattr(sys, "argv", ["series_liquidity_risk.py",
                                         "--state-path", str(state),
                                         "--db-path", str(tmp_path / "nope.db"),
                                         *argv])
        return slr.main()

    def test_json_output_keys_and_exit_0(self, monkeypatch, tmp_path, capsys):
        assert self._run_main(monkeypatch, tmp_path, "--json") == 0
        data = json.loads(capsys.readouterr().out)
        for key in ("btc_total", "eth_total", "overlap_windows",
                    "overlap_exposure", "correlated_exposure", "bankroll",
                    "cap_dollars", "cap_exceeded", "vol_spike_detected",
                    "vol_scale", "series_detail", "timestamp"):
            assert key in data
        assert data["overlap_windows"] == ["W1"]
        assert data["cap_exceeded"] is False

    def test_human_output_reports_cap_and_series(self, monkeypatch, tmp_path, capsys):
        assert self._run_main(monkeypatch, tmp_path) == 0
        out = capsys.readouterr().out
        assert "Series Liquidity Risk Budget" in out
        assert "Cap exceeded: NO ok" in out
        assert "W1" in out and "OVERLAP" in out

    def test_exit_1_when_cap_exceeded(self, monkeypatch, tmp_path, capsys):
        state = _write_state(tmp_path, start_balance=1000.0,
                             positions=[_pos("BTC", 1000.0, "W1"),
                                        _pos("ETH", 1000.0, "W1")])
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path", str(state),
                                         "--db-path", str(tmp_path / "nope.db")])
        assert slr.main() == 1
        out = capsys.readouterr().out
        assert "Cap exceeded: YES !" in out

    def test_json_exit_1_when_cap_exceeded(self, monkeypatch, tmp_path, capsys):
        state = _write_state(tmp_path, start_balance=1000.0,
                             positions=[_pos("BTC", 1000.0, "W1"),
                                        _pos("ETH", 1000.0, "W1")])
        monkeypatch.setattr(sys, "argv", ["prog", "--json",
                                         "--state-path", str(state),
                                         "--db-path", str(tmp_path / "nope.db")])
        assert slr.main() == 1
        data = json.loads(capsys.readouterr().out)
        assert data["cap_exceeded"] is True
        assert data["cap_dollars"] == pytest.approx(150.0)

    def test_missing_state_file_is_empty_not_crash(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path",
                                         str(tmp_path / "nope.json"),
                                         "--db-path", str(tmp_path / "nope.db")])
        assert slr.main() == 0
        out = capsys.readouterr().out
        assert "Bankroll: $10000.00" in out
        assert "Cap exceeded: NO ok" in out