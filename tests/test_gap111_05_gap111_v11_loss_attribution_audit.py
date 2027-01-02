#!/usr/bin/env python3
"""GAP111-05 third-pass edge audit: tools/v11_loss_attribution.py.

Existing suites leave open these edges (GAP57-13, GAP106-15 and
test_v11_loss_attribution.py pin the basics; this file adds what they leave
open, EP/BVA/error-guessing):

G1 parse_ticker / parse_kalshi_ticker
  - empty string -> ("", "unparsed", None, "unparsed")
  - lowercase "kx..." -> unparsed; lowercase asset after "KX" -> unparsed
  - Poly slug with no trailing close stamp -> close_dt None, convention slug
  - uppercase Poly slug with "...Z" close -> parsed, asset/timeframe lowercased
  - Kalshi ticker with trailing junk after the 11-char date still parses
  - invalid Kalshi date string raises ValueError (no try/except)

G2 minutes_left
  - exactly 0.0 at close, negative after close (no clamping), naive vs aware
    order ts raises TypeError, invalid ts raises ValueError

G3 calibration_lambda
  - empty wins with non-empty model/market raises ZeroDivisionError
    (observed is computed before the denominator guard)
  - mismatched list lengths uses the three means, no length check
  - NaN input yields None via the isfinite guard

G4 _parse_exit_key
  - extra trailing part shifts parts[-3] so the key is rejected (None)
  - empty trailing extra -> float("") ValueError -> None
  - negative qty and huge 10-digit epoch accepted (current behavior)
  - scientific-notation qty "1e3" accepted by float()

G5 _join_exit
  - qty tolerance: 9e-7 accepted, 2e-6 rejected (boundary is strict > 1e-6)
  - NaN qty in the exit key matches ANY order (abs(nan - x) > eps is False)
  - exit applied exactly at entry ts -> delta 0.0 accepted
  - order contracts None treated as 0.0, so a qty-0 exit joins

G6 _nearest_signal
  - tie on delta picks the first signal in list order (stable sort)
  - exactly 180s inclusive; 181s not
  - skips model_prob None, wrong side/ticker and non-llm_consensus types

G7 _agg_rows
  - equal counts sorted by string key (a before b)
  - falsy key "" collapses to "unknown"; None pnl skips the amount but keeps n
  - market_won 2 counts in n but in neither W nor L ("0/0")

G8 build_report / main
  - Poly-only trades: total P&L 0.0, recovered Poly fills listed separately
  - status_unhandled row: counted in total P&L but not in settled/exits or the
    reconciliation ledger count (current inconsistency, pinned)
  - settled row with model_prob but market_prob None raises TypeError
    (sum over None) - current behavior
  - zero gross win with a loss: profit factor None, text "undefined"
  - main with real missing DBs prints "no trades read" to stderr, returns 1
  - main writes markdown (no --json) and prints the summary JSON

Deliberately out of scope: writing the report to docs/, live DB access, any
production edit (this audit is test-side only). Pure/mocked fixtures; no live
network, keys or services. DRY-only, ASCII only.
"""

import datetime as dt
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "v11_loss_attribution_gap111_05",
    REPO / "tools" / "v11_loss_attribution.py",
)
v11 = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = v11
spec.loader.exec_module(v11)

UTC = dt.timezone.utc


def _trade(**kw):
    base = {
        "venue": "kalshi",
        "trade_type": "buy_to_settlement",
        "realized_pnl_dollars": 0.0,
        "market_won": 1,
        "model_prob": None,
        "market_prob": 0.5,
    }
    base.update(kw)
    return base


def _exit_row(ticker, qty, applied_at, pnl=-1.0):
    return {
        "market_ticker": ticker,
        "idempotency_key": f"exit:{ticker}:detail-1234567890:{qty}:1.0",
        "applied_at": applied_at,
        "realized_pnl_dollars": pnl,
    }


# --- G1: ticker parsing ---------------------------------------------------

def test_parse_ticker_empty_and_lowercase_unparsed():
    assert v11.parse_ticker("") == ("", "unparsed", None, "unparsed")
    assert v11.parse_ticker("kxbtc15m-26DEC051900-00") == (
        "kxbtc15m-26DEC051900-00", "unparsed", None, "unparsed"
    )
    # starts with uppercase KX but a lowercase asset: the Kalshi regex is
    # case-sensitive on the asset, so the whole ticker is unparsed.
    assert v11.parse_ticker("KXbtc15m-26DEC051900-00") == (
        "unparsed", "unparsed", None, "Kalshi ticker convention"
    )


def test_parse_ticker_poly_missing_close_time_and_uppercase_slug():
    assert v11.parse_ticker("cpceth-eth-updown-1d-2026-12-08") == (
        "eth", "1d", None, "slug convention"
    )
    asset, timeframe, close, convention = v11.parse_ticker(
        "cpcBTC-BTC-UP-DOWN-1D-2026-12-08-2200Z"
    )
    assert (asset, timeframe, convention) == ("btc", "1d", "slug convention")
    assert close == dt.datetime(2026, 12, 8, 22, 0, tzinfo=UTC)


def test_parse_kalshi_ticker_trailing_junk_and_invalid_date():
    asset, timeframe, close, convention = v11.parse_ticker(
        "KXBTC15M-26DEC051900-00-EXTRA"
    )
    assert (asset, timeframe, convention) == ("BTC", "15M",
                                             "Kalshi ticker convention")
    assert close == dt.datetime(2026, 12, 6, tzinfo=UTC)
    # No try/except: an unparseable date string raises ValueError.
    with pytest.raises(ValueError):
        v11.parse_kalshi_ticker("KXBTC15M-XXDEC051900-00")


# --- G2: minutes_left -----------------------------------------------------

def test_minutes_left_zero_negative_naive_and_invalid():
    close = dt.datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    assert v11.minutes_left("2026-12-05T23:59:00+00:00", close) == 1.0
    assert v11.minutes_left("2026-12-06T00:00:00+00:00", close) == 0.0
    # No clamping: an order stamped after the close goes negative.
    assert v11.minutes_left("2026-12-06T00:01:00+00:00", close) == -1.0
    # Naive vs aware datetimes raise TypeError; invalid strings raise ValueError.
    with pytest.raises(TypeError):
        v11.minutes_left("2026-12-05T23:59:00", close)
    with pytest.raises(ValueError):
        v11.minutes_left("not-a-time", close)


# --- G3: calibration_lambda ----------------------------------------------

def test_calibration_lambda_empty_wins_raises_zero_division():
    # observed is computed before the denom guard, so empty wins raises even
    # when the denominator would also be zero.
    with pytest.raises(ZeroDivisionError):
        v11.calibration_lambda([0.8], [0.7], [])


def test_calibration_lambda_mismatched_lengths_uses_means():
    # model has 1 element, market 1, wins 2: no length check; observed is 0.5
    # and the clipped lambda is 1.0.
    lam = v11.calibration_lambda([0.8], [0.7], [1, 0])
    assert lam == 1.0


def test_calibration_lambda_nan_input_returns_none():
    assert v11.calibration_lambda([float("nan")], [0.5], [1]) is None


# --- G4: _parse_exit_key --------------------------------------------------

def test_parse_exit_key_extra_trailing_part_rejected():
    # parts[-3] shifts to "1.0", which carries no epoch, so the key is rejected.
    assert v11._parse_exit_key(
        "exit:T:detail-1234567890:1.0:2.0:3.0"
    ) is None


def test_parse_exit_key_empty_extra_returns_none():
    assert v11._parse_exit_key("exit:T:detail-1234567890:1.0:") is None


def test_parse_exit_key_negative_qty_huge_epoch_and_scientific_qty():
    parsed = v11._parse_exit_key("exit:T:detail-9999999999:-1.5:2.0")
    assert parsed == {"ticker": "T", "epoch_s": 9999999999,
                      "qty": -1.5, "extra": 2.0}
    sci = v11._parse_exit_key("exit:T:detail-1234567890:1e3:2.0")
    assert sci is not None and sci["qty"] == 1000.0


# --- G5: _join_exit -------------------------------------------------------

def test_join_exit_qty_tolerance_boundary():
    order = {"ticker": "T", "contracts": 10.0,
             "ts": "2026-12-05T14:00:00"}
    # 9e-7 away: inside the strict 1e-6 tolerance, so it joins.
    assert v11._join_exit(
        order, [_exit_row("T", "10.0000009", "2026-12-05T14:05:00")]
    ) is not None
    # 2e-6 away: outside, so no candidate.
    assert v11._join_exit(
        order, [_exit_row("T", "10.000002", "2026-12-05T14:05:00")]
    ) is None


def test_join_exit_nan_qty_matches_any_order():
    # abs(nan - 10) > 1e-6 is False, so a NaN qty is a candidate for any order.
    order = {"ticker": "T", "contracts": 10.0,
             "ts": "2026-12-05T14:00:00"}
    joined = v11._join_exit(
        order, [_exit_row("T", "nan", "2026-12-05T14:05:00")]
    )
    assert joined is not None
    assert math.isnan(joined[3]["qty"])


def test_join_exit_zero_delta_and_null_contracts():
    order = {"ticker": "T", "contracts": 10.0,
             "ts": "2026-12-05T14:00:00"}
    joined = v11._join_exit(
        order, [_exit_row("T", "10.0", "2026-12-05T14:00:00")]
    )
    assert joined is not None and joined[0] == 0.0
    # contracts None is coerced to 0.0, so a qty-0 exit joins.
    null_order = {"ticker": "T", "contracts": None,
                  "ts": "2026-12-05T14:00:00"}
    assert v11._join_exit(
        null_order, [_exit_row("T", "0.0", "2026-12-05T14:05:00")]
    ) is not None


# --- G6: _nearest_signal --------------------------------------------------

def test_nearest_signal_tie_picks_first_in_list():
    ts = "2026-12-05T14:00:00"
    signals = [
        {"type": "llm_consensus", "model_prob": 0.9, "ticker": "T",
         "side": "yes", "ts": ts},
        {"type": "llm_consensus", "model_prob": 0.4, "ticker": "T",
         "side": "yes", "ts": ts},
    ]
    order = {"ticker": "T", "side": "yes", "ts": "2026-12-05T14:00:01"}
    assert v11._nearest_signal(order, signals)["model_prob"] == 0.9


def test_nearest_signal_180s_inclusive_and_skips():
    order = {"ticker": "T", "side": "yes", "ts": "2026-12-05T14:00:00"}
    within = [{"type": "llm_consensus", "model_prob": 0.7, "ticker": "T",
               "side": "yes", "ts": "2026-12-05T14:03:00"}]  # exactly 180s
    assert v11._nearest_signal(order, within) is not None
    outside = [{"type": "llm_consensus", "model_prob": 0.7, "ticker": "T",
                "side": "yes", "ts": "2026-12-05T14:03:01"}]
    assert v11._nearest_signal(order, outside) is None
    skipped = [
        {"type": "llm_consensus", "model_prob": None, "ticker": "T",
         "side": "yes", "ts": "2026-12-05T14:00:01"},
        {"type": "llm_consensus", "model_prob": 0.7, "ticker": "T",
         "side": "no", "ts": "2026-12-05T14:00:01"},
        {"type": "other", "model_prob": 0.9, "ticker": "T", "side": "yes",
         "ts": "2026-12-05T14:00:01"},
    ]
    assert v11._nearest_signal(order, skipped) is None


# --- G7: _agg_rows --------------------------------------------------------

def test_agg_rows_ties_sorted_by_string_key():
    trades = [
        {"entry_bucket": "b", "market_won": 1, "realized_pnl_dollars": 1.0},
        {"entry_bucket": "a", "market_won": 0, "realized_pnl_dollars": -1.0},
    ]
    lines = v11._agg_rows(trades, "entry_bucket")
    assert lines[2].startswith("| a | 1 | 0/1 | $-1.0000 | - |")
    assert lines[3].startswith("| b | 1 | 1/0 | $1.0000 | - |")


def test_agg_rows_falsy_key_unknown_and_none_pnl():
    trades = [
        {"entry_bucket": "", "market_won": None,
         "realized_pnl_dollars": None},
        {"entry_bucket": "x", "market_won": None,
         "realized_pnl_dollars": None},
    ]
    lines = v11._agg_rows(trades, "entry_bucket")
    assert "| unknown | 1 | 0/0 | $0.0000 | - |" in lines
    assert "| x | 1 | 0/0 | $0.0000 | - |" in lines


def test_agg_rows_market_won_two_counts_neither():
    lines = v11._agg_rows(
        [{"entry_bucket": "z", "market_won": 2,
          "realized_pnl_dollars": 0.0}], "entry_bucket"
    )
    assert "| z | 1 | 0/0 | $0.0000 | - |" in lines


# --- G8: build_report / main ---------------------------------------------

def test_build_report_poly_only_total_zero_but_poly_pnl_listed():
    trades = [_trade(venue="polymarket_us",
                    trade_type="fill_recovery_row",
                    realized_pnl_dollars=1.5, market_won=1)]
    text, summary = v11.build_report(trades, {})
    assert summary["total_pnl_dollars"] == 0.0
    assert summary["settled_n"] == 0
    assert "| recovered Poly US fills | 1 | $1.5000 |" in text
    assert "| kalshi ledger rows | 0 | $0.0000 |" in text


def test_build_report_unhandled_status_in_total_not_ledger():
    trades = [
        _trade(realized_pnl_dollars=2.0, market_won=1),
        _trade(trade_type="early_exit", realized_pnl_dollars=-0.5,
               market_won=None),
        _trade(trade_type="status_unhandled", realized_pnl_dollars=7.0,
               market_won=None),
    ]
    text, summary = v11.build_report(trades, {})
    assert summary["total_pnl_dollars"] == 8.5
    assert summary["settled_pnl_dollars"] == 2.0
    assert summary["exit_pnl_dollars"] == -0.5
    assert summary["settled_n"] == 1
    # total includes the unhandled row; the ledger count does not.
    assert "| kalshi ledger rows | 2 | $8.5000 |" in text
    assert "The historical total P&L is `$8.5000`" in text


def test_build_report_settled_missing_market_prob_raises_type_error():
    trade = _trade(model_prob=0.6, market_prob=None,
                   realized_pnl_dollars=0.5, market_won=1)
    with pytest.raises(TypeError):
        v11.build_report([trade], {})


def test_build_report_zero_gross_win_profit_factor_zero():
    # gross_win 0 with gross_loss > 0 gives pf 0.0, not None: None is only
    # returned when gross_loss is zero (division guard).
    trades = [_trade(realized_pnl_dollars=-1.0, market_won=0)]
    text, summary = v11.build_report(trades, {})
    assert summary["profit_factor"] == 0.0
    assert "Settled gross profit: `$0.0000`; gross loss: `$1.0000`" in text
    assert "- Settled profit factor: `0.000`." in text


def test_main_empty_real_dbs_returns_1(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(v11, "KALSHI_DB", tmp_path / "no_kalshi.db")
    monkeypatch.setattr(v11, "POLY_DB", tmp_path / "no_poly.db")
    monkeypatch.setattr(v11, "MARKOUT_LOG", tmp_path / "no_markout.jsonl")
    monkeypatch.setattr(sys, "argv", ["v11_loss_attribution.py"])
    assert v11.main() == 1
    assert "no trades read" in capsys.readouterr().err


def test_main_writes_markdown_without_json(monkeypatch, tmp_path, capsys):
    trades = [_trade(realized_pnl_dollars=1.0, market_won=1)]
    monkeypatch.setattr(v11, "load_trades", lambda: (trades, {"x": 1}))
    out = tmp_path / "nested" / "report.md"
    monkeypatch.setattr(sys, "argv",
                        ["v11_loss_attribution.py", "--out", str(out)])
    assert v11.main() == 0
    assert "# HydrogenBot v11 Loss Attribution" in out.read_text()
    assert json.loads(capsys.readouterr().out)["total_pnl_dollars"] == 1.0