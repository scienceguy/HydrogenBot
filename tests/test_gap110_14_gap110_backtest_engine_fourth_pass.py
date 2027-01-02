#!/usr/bin/env python3
"""GAP110-14: DRY-only fourth-pass edge audit of backtest_engine.py.

Path note: the task name says tools/backtest_engine.py, but that path does not
exist. The audited module is /opt/HydrogenBot/backtest_engine.py (743 lines);
scripts/backtest_engine.py is a separate 548-line CLI wrapper. This file pins
edges that the earlier passes (test_backtest_engine.py, test_gap100_22...,
test_gap63_05...) leave open:

  * run_backtest metric buckets for a zero-PnL trade: counted as not-won but
    neither win nor loss, so profit_factor 0.0, avg_win/avg_loss 0.0,
    sharpe 0.0, and gross_edge still reflects the entry price;
  * zero-variance multi-trade sharpe (std == 0 with n > 1 -> 0.0), which the
    single-trade sharpe test does not cover;
  * zero/negative starting_balance in run_backtest (no trades, no exception);
  * replay_backtest starting from params.STARTING_BALANCE rather than the
    run_backtest default of 10.0;
  * print_results mutating its input list in place (sorted by
    total_pnl / (max_drawdown + 0.01)), top=0 header-only output, and
    .get defaults for missing optional metrics;
  * print_best requiring metric keys that print_results defaults (KeyError);
  * save_results writing non-finite metrics as Infinity JSON constants
    (strict JSON parsers reject them) and rejecting a run_backtest result
    that has no "params" key (KeyError);
  * parameter_grid cardinalities (quick 486, full 663552), quick bands all
    valid, and a full-grid inverted band (ENTRY_BAND_MIN 86 > ENTRY_BAND_MAX
    55) being a silent no-trade rather than a crash;
  * _backtest_one attaching the raw combo under "params" and filling missing
    keys from StratParams defaults;
  * simulate_trade window boundaries: start == end == minutes_in (15), and
    minutes_in 15.5 accepted vs 15.5001/0 rejected;
  * _default_settlement_yes_won with malformed strings/containers (None);
  * replay_backtest's NO-direction labels being inverted (a losing NO prints
    "NOWin", a winning NO prints "YESwin") - pinned as current behavior;
  * _compute_slippage with non-finite contracts/notional/price/spread.

Characterization tests pin current behavior, including the inverted replay NO
labels and the strict-JSON serialization hazard (Infinity). No production
edits; pure/mocked fixtures; no live path, network, keys, or services. ASCII.
"""

import importlib.util
import json
import math
import os
import sys

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import backtest_engine as be

_ROOT = "/opt/HydrogenBot"


def _load_real_market_finder():
    """Load market_finder from disk so mocked sys.modules entries cannot leak in."""
    spec = importlib.util.spec_from_file_location(
        "_gap110_14_market_finder", os.path.join(_ROOT, "market_finder.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._parse_api_time


_REAL_PARSE_API_TIME = _load_real_market_finder()


@pytest.fixture(autouse=True)
def _real_time_parsing(monkeypatch):
    monkeypatch.setattr(be, "_parse_api_time", _REAL_PARSE_API_TIME)


def _market(**overrides):
    market = {
        "ticker": "T",
        "open_time": "2024-01-01T00:00:00Z",
        "close_time": "2024-01-01T00:15:00Z",
        "minute_quotes": {14: (75.0, 77.0), 15: (76.0, 78.0)},
        "minute_depth": {14: {"yes_vol": 100, "no_vol": 100},
                         15: {"yes_vol": 100, "no_vol": 100}},
        "expiration_value": 100.0,
        "floor_strike": 50.0,
    }
    market.update(overrides)
    return market


def _final_taker_params(**overrides):
    kwargs = dict(
        STRATEGY_MODE="final_taker",
        ENTRY_WINDOW_START_MIN=14.0,
        ENTRY_WINDOW_END_MIN=15.0,
        ENTRY_BAND_MIN=75,
        ENTRY_BAND_MAX=99,
    )
    kwargs.update(overrides)
    return be.StratParams(**kwargs)


def _fixed_fees(monkeypatch, buy, sell):
    monkeypatch.setattr(be, "buy_cash_out", lambda n, p, taker=False: buy)
    monkeypatch.setattr(be, "sell_cash_in", lambda n, p, taker=False: sell)


def _price_fees(monkeypatch):
    monkeypatch.setattr(be, "buy_cash_out", lambda n, p, taker=False: n * p)
    monkeypatch.setattr(be, "sell_cash_in", lambda n, p, taker=False: n * p)


# --- run_backtest metric edges ---------------------------------------------


def test_single_zero_pnl_trade_is_not_a_win_or_loss(monkeypatch):
    _fixed_fees(monkeypatch, 6.0, 6.0)
    result = be.run_backtest(_final_taker_params(), [_market()])
    assert result["n_trades"] == 1
    assert result["trades"][0]["pnl"] == 0.0
    assert result["trades"][0]["won"] is False
    assert result["win_rate"] == 0.0
    assert result["profit_factor"] == 0.0
    assert result["avg_win"] == 0.0
    assert result["avg_loss"] == 0.0
    assert result["sharpe"] == 0.0
    assert result["max_drawdown"] == 0.0
    assert result["total_pnl"] == 0.0
    assert result["final_balance"] == 10.0
    assert result["avg_entry_cents"] == 77.0
    assert result["gross_edge_cents"] == -77.0


def test_identical_trades_zero_variance_gives_sharpe_zero(monkeypatch):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    result = be.run_backtest(
        _final_taker_params(), [_market(ticker="A"), _market(ticker="B")])
    assert result["n_trades"] == 2
    assert result["total_pnl"] == 2.0
    assert result["win_rate"] == 1.0
    assert result["profit_factor"] == float("inf")
    assert result["avg_win"] == 1.0
    assert result["avg_loss"] == 0.0
    assert result["sharpe"] == 0.0  # std == 0 with n == 2
    assert result["max_drawdown"] == 0.0


@pytest.mark.parametrize("balance", [0.0, -5.0])
def test_non_positive_starting_balance_produces_no_trades(monkeypatch, balance):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    result = be.run_backtest(
        _final_taker_params(), [_market()], starting_balance=balance)
    assert result["n_trades"] == 0
    assert result["total_pnl"] == 0.0
    assert result["final_balance"] == balance
    assert result["profit_factor"] == 0.0


# --- replay_backtest starting balance and NO labels ------------------------


def test_replay_uses_params_starting_balance(monkeypatch):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    params = _final_taker_params(STARTING_BALANCE=1000.0)
    replayed = be.replay_backtest(params, [_market()])
    assert replayed["final_balance"] == pytest.approx(1001.0)
    direct = be.run_backtest(params, [_market()], starting_balance=10.0)
    assert direct["final_balance"] == pytest.approx(11.0)


def test_replay_no_direction_labels_are_inverted(monkeypatch, capsys):
    _price_fees(monkeypatch)
    market = _market(
        minute_quotes={14: (20.0, 21.0), 15: (20.0, 21.0)},
        minute_depth={14: {"yes_vol": 100, "no_vol": 100},
                      15: {"yes_vol": 100, "no_vol": 100}},
    )
    be.replay_backtest(_final_taker_params(), [dict(market, expiration_value=100.0)])
    loss_line = [l for l in capsys.readouterr().out.splitlines() if "tkr" in l][0]
    be.replay_backtest(_final_taker_params(), [dict(market, expiration_value=0.0)])
    win_line = [l for l in capsys.readouterr().out.splitlines() if "tkr" in l][0]
    # Current labels are inverted relative to the direction and PnL sign.
    assert " NO " in loss_line and "NOWin" in loss_line and "pnl=-0.80" in loss_line
    assert " NO " in win_line and "YESwin" in win_line and "pnl=0.20" in win_line


# --- print_results / print_best contracts -----------------------------------


def test_print_results_sorts_input_list_in_place(capsys):
    base = dict(ev=0.0, total_pnl=0.0, n_trades=1, win_rate=0.5, max_drawdown=0.0)
    results = [
        dict(base, params={"tag": "p1"}, total_pnl=5.0, max_drawdown=0.50),
        dict(base, params={"tag": "p2"}, total_pnl=20.0, max_drawdown=0.01),
        dict(base, params={"tag": "p3"}, total_pnl=100.0, max_drawdown=0.0),
    ]
    be.print_results(results, 10, 3, top=10)
    capsys.readouterr()
    # In-place sort by total_pnl / (max_drawdown + 0.01), descending.
    assert [r["params"]["tag"] for r in results] == ["p3", "p2", "p1"]


def test_print_results_top_zero_prints_header_only(capsys):
    be.print_results([{"params": {}, "ev": 0.0, "total_pnl": 1.0,
                       "n_trades": 1, "win_rate": 0.5, "max_drawdown": 0.0}],
                     1, 1, top=0)
    out = capsys.readouterr().out
    assert "BACKTEST RESULTS" in out
    assert [line for line in out.splitlines() if line.strip()[:1].isdigit()] == []


def test_print_results_tolerates_missing_optional_metrics(capsys):
    be.print_results([{"params": {}, "ev": 0.5, "total_pnl": 1.0,
                       "n_trades": 2, "win_rate": 0.5, "max_drawdown": 0.0}],
                     1, 1, top=10)
    out = capsys.readouterr().out
    assert "0.00" in out  # PF/avgWin/avgLoss/Sharpe .get defaults
    assert "0.0" in out   # avgEntry/edge .get defaults


def test_print_best_requires_metric_keys():
    with pytest.raises(KeyError, match="profit_factor"):
        be.print_best([{"params": {}, "ev": 0.5, "total_pnl": 1.0,
                        "n_trades": 2, "win_rate": 0.5,
                        "max_drawdown": 0.0, "final_balance": 11.0}])


# --- save_results serialization and required "params" -----------------------


def test_save_results_writes_non_finite_as_json_infinity(tmp_path):
    result = {"params": {"tag": "x"}, "ev": 1.0, "total_pnl": 1.0, "n_trades": 1,
              "win_rate": 1.0, "avg_entry_cents": 77.0, "gross_edge_cents": 23.0,
              "max_drawdown": 0.0, "profit_factor": float("inf"),
              "avg_win": 1.0, "avg_loss": 0.0, "sharpe": 0.0,
              "final_balance": 11.0, "trades": []}
    out_path = tmp_path / "results.json"
    be.save_results([result], 1, 1, str(out_path))
    raw = out_path.read_text()
    assert "Infinity" in raw

    def reject(token):
        raise ValueError("non-standard JSON constant: " + token)

    with pytest.raises(ValueError, match="non-standard JSON"):
        json.loads(raw, parse_constant=reject)
    data = json.loads(raw)
    assert data["n_markets"] == 1
    assert data["n_combos"] == 1
    assert "trades" not in data["results"][0]
    assert data["results"][0]["profit_factor"] == float("inf")


def test_save_results_rejects_run_backtest_result_without_params(monkeypatch, tmp_path):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    result = be.run_backtest(_final_taker_params(), [_market()])
    assert "params" not in result
    with pytest.raises(KeyError, match="params"):
        be.save_results([result], 1, 1, str(tmp_path / "out.json"))


# --- parameter_grid cardinalities and inverted bands -------------------------


def test_parameter_grid_cardinalities_and_inverted_band(monkeypatch):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    quick = list(be.parameter_grid(quick=True))
    assert len(quick) == 486
    assert all(c["STRATEGY_MODE"] == "final_taker" for c in quick)
    assert all(c["ENTRY_BAND_MIN"] < c["ENTRY_BAND_MAX"] for c in quick)

    full_count = 0
    inverted = None
    for combo in be.parameter_grid(quick=False):
        full_count += 1
        if combo["ENTRY_BAND_MIN"] == 86 and combo["ENTRY_BAND_MAX"] == 55:
            inverted = combo
    assert full_count == 663552
    assert inverted is not None

    result = be.run_backtest(be.StratParams(**inverted), [_market()])
    assert result["n_trades"] == 0
    assert result["total_pnl"] == 0.0
    assert result["profit_factor"] == 0.0


# --- _backtest_one worker ----------------------------------------------------


def test_backtest_one_attaches_combo_and_fills_defaults(monkeypatch):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    be.init_worker([_market()])
    combo = {"STRATEGY_MODE": "final_taker"}
    result = be._backtest_one((combo, 10.0, None))
    assert result["params"] is combo
    assert result["n_trades"] == 1
    assert result["total_pnl"] == 1.0
    assert result["trades"][0]["entry_price"] == 77.0


# --- simulate_trade window boundaries ---------------------------------------


def test_entry_window_start_equals_end_equals_minutes_in(monkeypatch):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    market = _market(minute_quotes={15: (75.0, 77.0)},
                     minute_depth={15: {"yes_vol": 100, "no_vol": 100}})
    params = _final_taker_params(ENTRY_WINDOW_START_MIN=15.0,
                                ENTRY_WINDOW_END_MIN=15.0)
    result = be.simulate_trade(market, params, balance=100.0)
    assert result is not None
    assert result["entry_price"] == 77.0
    assert result["won"] is True
    assert result["minutes_in"] == 15.0


@pytest.mark.parametrize("close_time,expected", [
    ("2024-01-01T00:15:30Z", True),        # exactly 15.5 minutes
    ("2024-01-01T00:15:30.006Z", False),   # 15.5001 minutes
])
def test_minutes_in_upper_boundary(monkeypatch, close_time, expected):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    result = be.simulate_trade(_market(close_time=close_time),
                              _final_taker_params(), balance=100.0)
    assert (result is not None) is expected


def test_zero_minute_market_is_rejected(monkeypatch):
    _fixed_fees(monkeypatch, 5.0, 6.0)
    market = _market(open_time="2024-01-01T00:15:00Z",
                     close_time="2024-01-01T00:15:00Z")
    assert be.simulate_trade(market, _final_taker_params(),
                            balance=100.0) is None


# --- _default_settlement_yes_won malformed inputs ---------------------------


@pytest.mark.parametrize("field", ["expiration_value", "floor_strike"])
@pytest.mark.parametrize("value", ["abc", " ", [], {}, object()])
def test_default_settlement_malformed_values_return_none(field, value):
    market = {"expiration_value": 100.0, "floor_strike": 50.0}
    market[field] = value
    assert be._default_settlement_yes_won(market) is None


# --- _compute_slippage non-finite inputs -------------------------------------


@pytest.mark.parametrize("contracts,price,notional,spread,expected", [
    (float("nan"), 1.0, 100.0, 1.0, 1.0),
    (float("inf"), 1.0, 100.0, 1.0, 1.0),
    (1.0, 1.0, float("nan"), 1.0, 2.0),
    (1.0, float("inf"), 100.0, 1.0, 0.5),
    (1.0, 1.0, 100.0, float("nan"), float("nan")),
])
def test_compute_slippage_non_finite_inputs(contracts, price, notional, spread,
                                            expected):
    # contracts is only used by the <= 0 guard, so nan/inf contracts fall
    # through to the notional-based estimate; nan notional and inf price hit
    # the 2x cap / 0.5x; a nan spread propagates.
    result = be._compute_slippage(contracts, price, notional, spread)
    if math.isnan(expected):
        assert math.isnan(result)
    else:
        assert result == expected