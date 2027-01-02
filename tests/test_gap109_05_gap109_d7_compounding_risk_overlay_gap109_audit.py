"""GAP109-05 third-pass edge audit: tools/edge_search/d7_compounding_risk_overlay.py.

Existing coverage: tests/test_gap12_08.py imports only MIN_SAMPLE_N; no test
exercises load_settlements, binary_fractional_kelly, cvar, ewma_vol or main().

Filled gaps (edge classes the existing suites leave open):
  G1 load_settlements: empty path list; malformed/blank/non-JSON lines; missing
     ticker/result/close_ts; duplicate timestamps (last write wins); result
     case sensitivity; close_ts 0 and fractional seconds (ms truncation);
     missing file (FileNotFoundError); non-numeric close_ts (ValueError);
     .zst dispatch through zstdcat (mocked subprocess, no compression binary
     needed); multi-path merge across plain and compressed inputs.
  G2 binary_fractional_kelly: p/P boundaries 0 and 1, haircut equality and
     one-above (off-by-one), P clipping at 1e-6/1-1e-6, p<=P and p>1 cases,
     cap vs max_fraction override (0, negative, larger), NaN/inf inputs,
     negative haircut (adds to p_hc).
  G3 cvar: empty, single element, alpha 0/1, out-of-range alpha 1.5 and -0.5
     (no validation; pinned current formula), all zeros, inf propagation,
     tuple input.
  G4 ewma_vol: empty/single, lam 0 and 1, lam outside [0,1] (1.5 -> 0.0),
     constant-series convergence, NaN/inf propagation.
  G5 main(): dry-run wiring with mocked vpin_features loaders -- empty tape
     (zero windows) and no-sizing window (p=0) both yield SUB-N / exit 1 /
     flat equity; a profitable window is pinned as the current flat-equity,
     sized_trades==0 behaviour (PINNED PRODUCTION GAP: the PnL block sits
     after `continue` and is unreachable).

GAPS FOUND, NOT FIXED (this lane is test-only; no production edits):
  - main(): the PnL accumulation after the `if n_contracts == 0: ... continue`
    branch is unreachable, so equity never changes from trades and
    sized_trades stays 0 even for profitable data.
  - The per-window n>=MIN_SAMPLE_N gate described in the module docstring is
    not enforced (only the final sized_trades < MIN_SAMPLE_N verdict is).
  - cvar/ewma_vol accept alpha/lam outside [0,1] without validation.

Pure/mocked fixtures only: no live network, no keys, no services, no
production source edits. ASCII only.
"""

import io
import json
import math
import subprocess

import pytest

from tools.edge_search import d7_compounding_risk_overlay as d7
from tools.edge_search.vpin_features import BookRow, TradeRow


def _write_jsonl(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    return path


def _settlement_file(path, ticker, result, close_ts):
    path.write_text(
        json.dumps({
            "record_type": "settlement",
            "ticker": ticker,
            "result": result,
            "close_ts": close_ts,
        }) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# G1 - load_settlements
# ---------------------------------------------------------------------------

def test_load_settlements_empty_paths_returns_empty_dict():
    assert d7.load_settlements([]) == {}


def test_load_settlements_parses_valid_and_skips_invalid_lines(tmp_path):
    path = tmp_path / "settlements.jsonl"
    path.write_text(
        json.dumps({"record_type": "settlement", "ticker": "T1",
                    "result": "yes", "close_ts": 1.5}) + "\n"
        + json.dumps({"record_type": "trade", "ticker": "T1",
                      "result": "yes", "close_ts": 2.0}) + "\n"
        + "\n"
        + "{not json}\n"
        + json.dumps({"record_type": "settlement", "result": "yes",
                      "close_ts": 3.0}) + "\n"
        + json.dumps({"record_type": "settlement", "ticker": "T2",
                      "result": "maybe", "close_ts": 4.0}) + "\n"
        + json.dumps({"record_type": "settlement", "ticker": "T3",
                      "result": "yes"}) + "\n",
        encoding="utf-8",
    )

    out = d7.load_settlements([str(path)])

    assert out == {"T1": {1500: "yes"}}


def test_load_settlements_duplicate_timestamp_last_write_wins(tmp_path):
    path = _write_jsonl(tmp_path / "s.jsonl", [
        {"record_type": "settlement", "ticker": "T", "result": "yes",
         "close_ts": 10},
        {"record_type": "settlement", "ticker": "T", "result": "no",
         "close_ts": 10},
    ])

    assert d7.load_settlements([str(path)]) == {"T": {10000: "no"}}


def test_load_settlements_result_and_ticker_validation(tmp_path):
    path = _write_jsonl(tmp_path / "s.jsonl", [
        {"record_type": "settlement", "ticker": "OK", "result": "yes",
         "close_ts": 1},
        {"record_type": "settlement", "ticker": "OK", "result": "no",
         "close_ts": 2},
        {"record_type": "settlement", "ticker": "UP", "result": "YES",
         "close_ts": 3},
        {"record_type": "settlement", "ticker": "LOW", "result": "No",
         "close_ts": 4},
        {"record_type": "settlement", "ticker": "BAD", "result": "unknown",
         "close_ts": 5},
        {"record_type": "settlement", "ticker": "", "result": "yes",
         "close_ts": 6},
        {"record_type": "settlement", "ticker": None, "result": "yes",
         "close_ts": 7},
    ])

    assert d7.load_settlements([str(path)]) == {"OK": {1000: "yes", 2000: "no"}}


def test_load_settlements_zero_and_fractional_close_ts(tmp_path):
    path = _write_jsonl(tmp_path / "s.jsonl", [
        {"record_type": "settlement", "ticker": "Z", "result": "yes",
         "close_ts": 0},
        {"record_type": "settlement", "ticker": "F", "result": "no",
         "close_ts": 1.23456},
    ])

    assert d7.load_settlements([str(path)]) == {"Z": {0: "yes"}, "F": {1234: "no"}}


def test_load_settlements_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        d7.load_settlements([str(tmp_path / "nope.jsonl")])


def test_load_settlements_non_numeric_close_ts_raises_valueerror(tmp_path):
    path = _write_jsonl(tmp_path / "s.jsonl", [
        {"record_type": "settlement", "ticker": "T", "result": "yes",
         "close_ts": "abc"},
    ])

    with pytest.raises(ValueError):
        d7.load_settlements([str(path)])


def test_load_settlements_zst_dispatches_zstdcat(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl.zst"
    line = json.dumps({"record_type": "settlement", "ticker": "ZT",
                       "result": "no", "close_ts": 7}) + "\n"

    class _FakeProc:
        def __init__(self, stdout):
            self.stdout = stdout

        def wait(self):
            return 0

    def fake_popen(cmd, **kw):
        assert cmd == ["zstdcat", str(path)]
        return _FakeProc(io.BytesIO(line.encode()))

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    assert d7.load_settlements([str(path)]) == {"ZT": {7000: "no"}}


def test_load_settlements_merges_plain_and_zst_paths(tmp_path, monkeypatch):
    plain = _write_jsonl(tmp_path / "a.jsonl", [
        {"record_type": "settlement", "ticker": "A", "result": "yes",
         "close_ts": 1},
    ])
    zst = tmp_path / "b.jsonl.zst"
    line = json.dumps({"record_type": "settlement", "ticker": "B",
                       "result": "no", "close_ts": 2}) + "\n"

    class _FakeProc:
        def __init__(self, stdout):
            self.stdout = stdout

        def wait(self):
            return 0

    def fake_popen(cmd, **kw):
        assert cmd == ["zstdcat", str(zst)]
        return _FakeProc(io.BytesIO(line.encode()))

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    assert d7.load_settlements([str(plain), str(zst)]) == {
        "A": {1000: "yes"},
        "B": {2000: "no"},
    }


# ---------------------------------------------------------------------------
# G2 - binary_fractional_kelly
# ---------------------------------------------------------------------------

def test_binary_fractional_kelly_no_edge_is_zero():
    assert d7.binary_fractional_kelly(0.5, 0.5) == 0.0
    # p == haircut ==> p_hc == 0, below any positive P
    assert d7.binary_fractional_kelly(0.03, 0.0) == 0.0


def test_binary_fractional_kelly_just_above_haircut_is_small_positive():
    f = d7.binary_fractional_kelly(0.0301, 0.0)
    assert 0.00009 < f < 0.00011


def test_binary_fractional_kelly_caps_at_max_fraction():
    assert d7.binary_fractional_kelly(1.0, 0.0) == d7.MAX_FRACTION
    assert d7.binary_fractional_kelly(1.0, 0.0, max_fraction=0.5) == 0.5


def test_binary_fractional_kelly_max_fraction_zero_and_negative():
    assert d7.binary_fractional_kelly(0.6, 0.5, max_fraction=0.0) == 0.0
    assert d7.binary_fractional_kelly(0.6, 0.5, max_fraction=-1.0) == 0.0


def test_binary_fractional_kelly_invalid_probabilities_floor_at_zero():
    assert d7.binary_fractional_kelly(-1.0, 0.5) == 0.0
    assert d7.binary_fractional_kelly(0.0, 0.5) == 0.0
    assert d7.binary_fractional_kelly(
        0.5, 0.5, calibration_haircut_pp=0.5) == 0.0


def test_binary_fractional_kelly_P_is_clipped_to_open_unit_interval():
    # P=-5 clips to 1e-6: p=0.6 with no haircut is a large edge, capped.
    assert d7.binary_fractional_kelly(
        0.6, -5.0, calibration_haircut_pp=0.0) == 0.25
    # P=5 clips to 1-1e-6: p=0.6 is below P -> 0
    assert d7.binary_fractional_kelly(
        0.6, 5.0, calibration_haircut_pp=0.0) == 0.0


def test_binary_fractional_kelly_non_finite_inputs():
    assert d7.binary_fractional_kelly(float("nan"), 0.5) == 0.0
    assert d7.binary_fractional_kelly(0.5, float("nan")) == 0.0
    assert d7.binary_fractional_kelly(float("inf"), 0.0) == 0.25
    assert d7.binary_fractional_kelly(float("-inf"), 0.0) == 0.0


def test_binary_fractional_kelly_haircut_zero_and_negative():
    assert d7.binary_fractional_kelly(
        0.6, 0.5, calibration_haircut_pp=0.0) == pytest.approx(0.2)
    # a negative haircut adds to p_hc (0.6 - (-0.1) = 0.7)
    assert d7.binary_fractional_kelly(
        0.6, 0.5, calibration_haircut_pp=-0.1) == 0.25


# ---------------------------------------------------------------------------
# G3 - cvar
# ---------------------------------------------------------------------------

def test_cvar_empty_returns_zero():
    assert d7.cvar([]) == 0.0


def test_cvar_single_element():
    assert d7.cvar([-5.0]) == 5.0
    assert d7.cvar([7.0]) == -7.0


def test_cvar_known_tail_alpha_095():
    assert d7.cvar([-10.0, -20.0, -30.0, -40.0]) == 40.0


def test_cvar_alpha_zero_is_mean_of_all():
    assert d7.cvar([-10.0, -20.0], 0.0) == 15.0


def test_cvar_alpha_one_is_worst_single():
    assert d7.cvar([-10.0, -20.0, -30.0], 1.0) == 30.0


def test_cvar_out_of_range_alpha_is_not_validated():
    # alpha 1.5 -> k=max(1, ceil(-0.75)) = 1 -> worst single
    assert d7.cvar([-10.0, -20.0, -30.0], 1.5) == 30.0
    # alpha -0.5 -> k=ceil(1.5*3)=4 -> whole sample mean
    assert d7.cvar([-10.0, -20.0, -30.0], -0.5) == 20.0


def test_cvar_all_zeros_and_tuple_input():
    assert d7.cvar([0.0, 0.0, 0.0]) == 0.0
    assert d7.cvar((-10.0, -20.0), 0.5) == 20.0


def test_cvar_inf_propagates():
    assert d7.cvar([float("inf")]) == float("-inf")
    assert d7.cvar([float("-inf")]) == float("inf")


# ---------------------------------------------------------------------------
# G4 - ewma_vol
# ---------------------------------------------------------------------------

def test_ewma_vol_empty_or_single_returns_zero():
    assert d7.ewma_vol([]) == 0.0
    assert d7.ewma_vol([2.0]) == 0.0


def test_ewma_vol_lam_zero_uses_last_observation():
    assert d7.ewma_vol([1.0, 2.0, 3.0], lam=0.0) == 3.0


def test_ewma_vol_lam_one_freezes_variance_at_zero():
    assert d7.ewma_vol([1.0, 2.0, 3.0], lam=1.0) == 0.0


def test_ewma_vol_lambda_outside_unit_interval_returns_zero():
    # lam=1.5 drives the EWMA variance negative; max(var, 0) floors it to 0.
    assert d7.ewma_vol([1.0, 2.0, 3.0], lam=1.5) == 0.0


def test_ewma_vol_constant_series_converges_to_abs_value():
    assert d7.ewma_vol([3.0] * 2000, lam=0.94) == pytest.approx(3.0, rel=1e-9)


def test_ewma_vol_non_finite_propagates():
    assert math.isnan(d7.ewma_vol([1.0, float("nan")]))
    assert d7.ewma_vol([1.0, float("inf")]) == float("inf")


# ---------------------------------------------------------------------------
# G5 - main() dry-run wiring (mocked vpin_features loaders)
# ---------------------------------------------------------------------------

def _fake_loaders(books, trades):
    def fake_books(path, since_ms, until_ms, ticker=None):
        return list(books)

    def fake_trades(path, since_ms, until_ms, ticker=None):
        return list(trades)

    return fake_books, fake_trades


def test_main_empty_tape_sub_n_exit_one(monkeypatch, tmp_path, capsys):
    queue = _settlement_file(
        tmp_path / "s.jsonl", "KXFOO-2026-12-30-12-00-00", "yes", 2000000)
    monkeypatch.setattr(d7, "SETTLEMENT_FILES", [str(queue)])

    rc = d7.main()
    out = capsys.readouterr().out

    assert rc == 1
    assert "windows_compounded: 0" in out
    assert "ending_equity: $10000.00" in out
    assert "D7 VERDICT: SUB-N" in out


def test_main_no_sizing_window_sub_n_flat_equity(monkeypatch, tmp_path, capsys):
    queue = _settlement_file(
        tmp_path / "s.jsonl", "KXBTC15M-2026-12-30-12-00-00", "no", 2000000)
    monkeypatch.setattr(d7, "SETTLEMENT_FILES", [str(queue)])
    books = [BookRow(ts=1999500000, yes_bid=10, yes_ask=20)]  # mid 15c -> P=0.15
    trades = [
        TradeRow(ts=1999600000, price_cents=80, size=1.0, side="BUY"),
        TradeRow(ts=1999600001, price_cents=80, size=1.0, side="BUY"),
    ]
    fake_books, fake_trades = _fake_loaders(books, trades)
    monkeypatch.setattr(d7, "load_books", fake_books)
    monkeypatch.setattr(d7, "load_trades", fake_trades)

    rc = d7.main()
    out = capsys.readouterr().out

    # p=0 (no profitable trades) -> f=0 -> sub_n_trades, equity never moves.
    assert rc == 1
    assert "ending_equity: $10000.00" in out
    assert "sized_trades: 0" in out
    assert "sub_n_trades: 2" in out
    assert "D7 VERDICT: SUB-N" in out


def test_main_profitable_window_flat_equity_pinned_dead_pnl_block(
        monkeypatch, tmp_path, capsys):
    queue = _settlement_file(
        tmp_path / "s.jsonl", "KXBTC15M-2026-12-30-12-00-00", "yes", 2000000)
    monkeypatch.setattr(d7, "SETTLEMENT_FILES", [str(queue)])
    books = [BookRow(ts=1999500000, yes_bid=10, yes_ask=20)]  # P=0.15
    trades = [
        TradeRow(ts=1999600000, price_cents=15, size=1.0, side="BUY"),
        TradeRow(ts=1999600001, price_cents=80, size=1.0, side="BUY"),
    ]
    fake_books, fake_trades = _fake_loaders(books, trades)
    monkeypatch.setattr(d7, "load_books", fake_books)
    monkeypatch.setattr(d7, "load_trades", fake_trades)

    rc = d7.main()
    out = capsys.readouterr().out

    # PINNED PRODUCTION GAP (not fixed by this test-only lane): both trades
    # are profitable (p=1.0, P=0.15 -> f=0.25, n_contracts>0), but the PnL
    # block sits after the n_contracts==0 `continue` and is unreachable, so
    # equity stays flat and sized_trades is 0. If a production fix lands,
    # update this test to the intended compounding assertion.
    assert rc == 1
    assert "ending_equity: $10000.00" in out
    assert "sized_trades: 0" in out
    assert "D7 VERDICT: SUB-N" in out