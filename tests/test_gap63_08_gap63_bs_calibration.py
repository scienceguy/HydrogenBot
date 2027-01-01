#!/usr/bin/env python3
"""Gap63-08 audit: scripts/bs_calibration.py Black-Scholes N(d2) calibration module.

Pure/mocked fixtures only: tmp_path ledgers/CSVs, no network, no keys, no
production source edits. Contracts under test (verified against the shipped
script at repo root):

  1. Core BS: bs_d2/bs_prob/cushion_z return None for unusable inputs
     (minutes_left<=0, spot<=0, strike<=0, sigma_annualized<=0); bs_prob is
     clamped to [0.001, 0.999] so log-loss/Brier stay finite; cushion_z is
     |ln(S/K)| / (sigma*sqrt(T)).
  2. Metrics: brier_score None on empty; calibration_bins equal-frequency,
     skips empty bins, bins are ordered by mean_predicted, n sums to n,
     calibration_error == mean_predicted - observed_frequency (4dp);
     expected_calibration_error None on empty, 0<=ECE<=1, 0.0 when perfectly
     calibrated; z_bin boundaries (2.00 -> "z>=2.00", 1.80 -> "1.80<=z<2.00",
     1.50 -> "1.50<=z<1.80", 1.00 -> "1.00<=z<1.50", else "z<1.00", None ->
     "unknown"); win_rate_by_z emits the fixed bucket order, skips empty
     buckets, and edge_over_price_pp == round((win_rate - mean_Nd2)*100, 2).
  3. CSV: load_realized enriches each usable row with p/z and optional
     entry_price, skips rows with unparsable core fields or p/z None, defaults
     symbol to ""; run_csv prints "No usable rows in <path>" and returns None
     when nothing is usable, else returns the print_report dict labelled with
     the CSV basename.
  4. CalibrationVerifier: JSONL ledger split into open entries (outcome None)
     and settled; record_entry validates four probabilities as finite numbers
     in [0.001, 0.999] (bool/NaN/Inf/out-of-range/non-numeric all ValueError)
     and supports the legacy kwargs; reconcile_settlement is idempotent per
     slug, sets outcome/settled_at/win (side/outcome parity) and appends once;
     snapshot returns n/open_positions plus per-source brier/ece/overall
     win-rate/mean_predicted/calibration_bins and win_rate_by_z == [].
  5. Gaps pinned (not weakened): (a) print_report([]) raises ZeroDivisionError
     (n=0); (b) CalibrationVerifier.should_halt raises KeyError 'brier' on any
     settled data because snapshot() has no top-level brier key, so its risk
     logic is dead; (c) the live snapshot() uses direct indexing, so a ledger
     record predating the four-probability API (missing one source key) raises
     KeyError; (d) should_halt/z logic is unreachable because
     win_rate_by_z is always [] from snapshot.

If a contract is not testable or the file does not carry it, the exact gap is
reported by a failing assertion -- not silently weakened.
"""
from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import bs_calibration as bs  # noqa: E402


CSV_FIELDS = [
    "symbol", "spot", "strike", "minutes_left",
    "sigma_annualized", "outcome", "entry_price",
]


def _write_csv(path, rows, fieldnames=CSV_FIELDS):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


def _row(spot="100", strike="101", minutes_left="30", sigma="0.5",
         outcome="1", entry_price="0.55", symbol="BTC"):
    return {
        "symbol": symbol, "spot": spot, "strike": strike,
        "minutes_left": minutes_left, "sigma_annualized": sigma,
        "outcome": outcome, "entry_price": entry_price,
    }


def _ledger_path(tmp_path):
    return tmp_path / "ledger" / "bs_calibration_ledger.jsonl"


def _rec(slug, p=0.6, outcome=None, side="yes", entry_price=0.55, z=1.2,
         symbol="BTC", strike=101.0, minutes_left=30.0, sigma=0.5,
         win=None):
    rec = {
        "slug": slug, "side": side, "entry_price": entry_price,
        "llm_prob": p, "market_mid": p, "model_win_prob": p,
        "momentum_boosted_q": p, "predicted_p": p, "z": z,
        "symbol": symbol, "strike": strike, "minutes_left": minutes_left,
        "sigma": sigma, "opened_at": "2027-01-01T00:00:00+00:00",
        "outcome": outcome, "source": "test", "metadata": {},
    }
    if win is not None:
        rec["win"] = win
    return rec


def _append_jsonl(path, recs):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")


# ---------------------------------------------------------------------------
# Core Black-Scholes
# ---------------------------------------------------------------------------

def test_bs_d2_matches_formula():
    spot, strike, minutes, sigma = 100.0, 105.0, 45.0, 0.45
    expected = (
        math.log(spot / strike)
        + (0.05 - 0.5 * sigma * sigma) * (minutes / bs.MINUTES_PER_YEAR)
    ) / (sigma * math.sqrt(minutes / bs.MINUTES_PER_YEAR))
    assert bs.bs_d2(spot, strike, minutes, sigma) == pytest.approx(expected)


@pytest.mark.parametrize("kwargs", [
    {"minutes_left": 0},
    {"minutes_left": -5},
    {"spot": 0},
    {"spot": -100},
    {"strike": 0},
    {"strike": -1},
    {"sigma_annualized": 0},
    {"sigma_annualized": -0.5},
])
def test_bs_d2_none_on_unusable_inputs(kwargs):
    args = {"spot": 100.0, "strike": 100.0, "minutes_left": 30.0,
            "sigma_annualized": 0.5}
    args.update(kwargs)
    assert bs.bs_d2(**args) is None


def test_bs_prob_clamps_into_001_0999():
    deep_itm = bs.bs_prob(100000.0, 1.0, 30.0, 0.5)
    deep_otm = bs.bs_prob(1.0, 100000.0, 30.0, 0.5)
    assert deep_itm == 0.999
    assert deep_otm == 0.001
    assert 0.001 <= bs.bs_prob(100.0, 101.0, 30.0, 0.5) <= 0.999


def test_bs_prob_none_when_d2_none():
    assert bs.bs_prob(100.0, 100.0, 0.0, 0.5) is None


def test_cushion_z_formula_and_zero_distance():
    spot, strike, minutes, sigma = 100.0, 110.0, 60.0, 0.4
    expected = abs(math.log(spot / strike)) / (sigma * math.sqrt(minutes / bs.MINUTES_PER_YEAR))
    assert bs.cushion_z(spot, strike, minutes, sigma) == pytest.approx(expected)
    assert bs.cushion_z(100.0, 100.0, 30.0, 0.5) == 0.0


@pytest.mark.parametrize("kwargs", [
    {"minutes_left": 0}, {"spot": 0}, {"strike": 0}, {"sigma_annualized": 0},
])
def test_cushion_z_none_on_unusable_inputs(kwargs):
    args = {"spot": 100.0, "strike": 100.0, "minutes_left": 30.0,
            "sigma_annualized": 0.5}
    args.update(kwargs)
    assert bs.cushion_z(**args) is None


def test_minutes_per_year_and_risk_free_constants():
    assert bs.MINUTES_PER_YEAR == 365.0 * 24.0 * 60.0 == 525600.0
    assert bs.RISK_FREE == 0.05


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def test_brier_score_empty_is_none_and_perfect_is_zero():
    assert bs.brier_score([], []) is None
    assert bs.brier_score([0.0, 1.0], [0, 1]) == 0.0


def test_brier_score_known_value():
    # ((0.3-0)**2 + (0.8-1)**2) / 2 = (0.09 + 0.04)/2
    assert bs.brier_score([0.3, 0.8], [0, 1]) == pytest.approx(0.065)


def test_calibration_bins_empty_is_empty():
    assert bs.calibration_bins([], []) == []


def test_calibration_bins_partition_and_are_sorted():
    probs = [0.05, 0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95]
    outcomes = [0, 0, 0, 1, 0, 1, 1, 1, 1, 1]
    bins = bs.calibration_bins(probs, outcomes, n_bins=5)
    assert len(bins) == 5
    assert sum(b["n"] for b in bins) == len(probs)
    means = [b["mean_predicted"] for b in bins]
    assert means == sorted(means)
    for b in bins:
        assert set(b) == {"bin", "n", "mean_predicted",
                          "observed_frequency", "calibration_error"}
        assert b["calibration_error"] == pytest.approx(
            round(b["mean_predicted"] - b["observed_frequency"], 4))
    assert [b["bin"] for b in bins] == [1, 2, 3, 4, 5]


def test_calibration_bins_skips_empty_bins_when_bins_gt_n():
    bins = bs.calibration_bins([0.2, 0.8], [0, 1], n_bins=10)
    assert len(bins) == 2
    assert sum(b["n"] for b in bins) == 2


def test_expected_calibration_error_empty_none_and_bounds():
    assert bs.expected_calibration_error([], []) is None
    ece = bs.expected_calibration_error(
        [0.1, 0.9, 0.4, 0.6], [0, 1, 0, 1], n_bins=2)
    assert 0.0 <= ece <= 1.0


def test_expected_calibration_error_perfect_is_zero():
    probs = [0.0, 0.0, 1.0, 1.0]
    outcomes = [0, 0, 1, 1]
    assert bs.expected_calibration_error(probs, outcomes, n_bins=2) == 0.0


@pytest.mark.parametrize("z,expected", [
    (None, "unknown"),
    (0.5, "z<1.00"),
    (0.999, "z<1.00"),
    (1.00, "1.00<=z<1.50"),
    (1.499, "1.00<=z<1.50"),
    (1.50, "1.50<=z<1.80"),
    (1.799, "1.50<=z<1.80"),
    (1.80, "1.80<=z<2.00"),
    (1.999, "1.80<=z<2.00"),
    (2.00, "z>=2.00"),
    (3.5, "z>=2.00"),
])
def test_z_bin_boundaries(z, expected):
    assert bs.z_bin(z) == expected


def test_win_rate_by_z_order_n_and_edge_formula():
    rows = [
        {"z": 0.5, "outcome": 0, "p": 0.40},
        {"z": 0.5, "outcome": 1, "p": 0.40},
        {"z": 1.2, "outcome": 1, "p": 0.70},
        {"z": None, "outcome": 1, "p": 0.55},
        {"z": 2.1, "outcome": 1, "p": 0.95},
    ]
    out = bs.win_rate_by_z(rows)
    assert [g["cushion"] for g in out] == [
        "z<1.00", "1.00<=z<1.50", "z>=2.00", "unknown",
    ]
    assert sum(g["n"] for g in out) == len(rows)
    for g in out:
        assert g["edge_over_price_pp"] == pytest.approx(
            round((g["win_rate"] - g["mean_Nd2"]) * 100, 2))
    z05 = next(g for g in out if g["cushion"] == "z<1.00")
    assert z05["n"] == 2
    assert z05["win_rate"] == 0.5
    assert z05["mean_Nd2"] == 0.40


def test_win_rate_by_z_skips_empty_buckets():
    out = bs.win_rate_by_z([{"z": 2.5, "outcome": 1, "p": 0.99}])
    assert len(out) == 1
    assert out[0]["cushion"] == "z>=2.00"
    assert out[0]["n"] == 1


def test_win_rate_by_z_unknown_bucket_for_none_z():
    out = bs.win_rate_by_z([{"z": None, "outcome": 0, "p": 0.5}])
    assert out[0]["cushion"] == "unknown"
    assert out[0]["win_rate"] == 0.0


# ---------------------------------------------------------------------------
# CSV I/O
# ---------------------------------------------------------------------------

def test_load_realized_enriches_p_and_z_and_entry_price(tmp_path):
    path = _write_csv(tmp_path / "r.csv", [
        _row(spot="100", strike="101", minutes_left="30", sigma="0.5",
             outcome="1", entry_price="0.55"),
    ])
    rows = bs.load_realized(path)
    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == "BTC"
    assert r["spot"] == 100.0 and r["strike"] == 101.0
    assert r["minutes_left"] == 30.0 and r["sigma"] == 0.5
    assert r["outcome"] == 1
    assert r["p"] == bs.bs_prob(100.0, 101.0, 30.0, 0.5)
    assert r["z"] == bs.cushion_z(100.0, 101.0, 30.0, 0.5)
    assert r["entry_price"] == 0.55


def test_load_realized_skips_malformed_and_degenerate_rows(tmp_path):
    path = _write_csv(tmp_path / "bad.csv", [
        _row(spot="not-a-number"),                 # unparsable spot
        _row(sigma="abc"),                         # unparsable sigma
        _row(outcome="abc"),                       # unparsable outcome
        _row(minutes_left="0"),                    # p/z None -> skipped
        _row(sigma="0"),                           # sigma 0 -> p/z None
        _row(spot="100", strike="101", minutes_left="30", sigma="0.5",
             outcome="1", entry_price="abc"),      # kept, entry_price dropped
        _row(spot="100", strike="101", minutes_left="30", sigma="0.5",
             outcome="0", entry_price=""),         # kept, no entry_price
    ])
    rows = bs.load_realized(path)
    assert len(rows) == 2
    assert all("entry_price" in r for r in rows) is False
    kept = [r for r in rows if r["outcome"] == 1]
    assert len(kept) == 1
    assert "entry_price" not in kept[0]
    assert "entry_price" not in rows[1]


def test_load_realized_symbol_defaults_empty_and_int_outcome(tmp_path):
    path = tmp_path / "nosym.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(
            f, fieldnames=["spot", "strike", "minutes_left",
                           "sigma_annualized", "outcome"],
        )
        w.writeheader()
        w.writerow({"spot": "100", "strike": "101", "minutes_left": "30",
                    "sigma_annualized": "0.5", "outcome": "1"})
    rows = bs.load_realized(path)
    assert len(rows) == 1
    assert rows[0]["symbol"] == ""
    assert rows[0]["outcome"] == 1


def test_load_realized_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        bs.load_realized(str(tmp_path / "nope.csv"))


def test_run_csv_empty_prints_and_returns_none(tmp_path, capsys):
    path = _write_csv(tmp_path / "empty.csv", [
        _row(spot="x"), _row(minutes_left="0"),
    ])
    assert bs.run_csv(str(path)) is None
    out = capsys.readouterr().out
    assert "No usable rows in" in out
    assert str(path) in out


def test_run_csv_good_returns_report_labelled_with_basename(tmp_path, capsys):
    path = _write_csv(tmp_path / "realized_2027.csv", [
        _row(spot="100", strike="101", minutes_left="30", sigma="0.5",
             outcome="1", entry_price="0.55"),
        _row(spot="100", strike="99", minutes_left="45", sigma="0.6",
             outcome="0", entry_price="0.45"),
    ])
    result = bs.run_csv(str(path))
    assert result is not None
    assert result["n"] == 2
    assert "realized_2027.csv" in capsys.readouterr().out
    assert set(result) == {
        "n", "brier", "ece", "calibration_bins",
        "win_rate_by_z", "overall_win_rate", "mean_predicted",
    }


# ---------------------------------------------------------------------------
# print_report
# ---------------------------------------------------------------------------

def test_print_report_returns_metrics_dict_and_prints_label(tmp_path, capsys):
    rows = bs.load_realized(_write_csv(tmp_path / "r.csv", [
        _row(spot="100", strike="101", minutes_left="30", sigma="0.5",
             outcome="1"),
        _row(spot="100", strike="99", minutes_left="45", sigma="0.6",
             outcome="0"),
    ]))
    out = bs.print_report(rows, "my-label")
    text = capsys.readouterr().out
    assert "my-label" in text
    assert out["n"] == 2
    assert out["brier"] == bs.brier_score([r["p"] for r in rows],
                                         [r["outcome"] for r in rows])
    assert out["ece"] == bs.expected_calibration_error(
        [r["p"] for r in rows], [r["outcome"] for r in rows])
    assert out["overall_win_rate"] == 0.5
    assert out["mean_predicted"] == pytest.approx(
        sum(r["p"] for r in rows) / 2)
    assert out["win_rate_by_z"] == bs.win_rate_by_z(rows)
    assert out["calibration_bins"] == bs.calibration_bins(
        [r["p"] for r in rows], [r["outcome"] for r in rows])


def test_print_report_empty_rows_raises_zero_division_pinned_gap():
    """Gap pinned: print_report([]) divides by n=0 (ZeroDivisionError)."""
    with pytest.raises(ZeroDivisionError):
        bs.print_report([])


# ---------------------------------------------------------------------------
# CalibrationVerifier
# ---------------------------------------------------------------------------

def test_verifier_empty_state_and_snapshot_message(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    assert v.entries == {}
    assert v.settled == []
    snap = v.snapshot()
    assert snap["n"] == 0
    assert snap["message"] == "no settled contracts yet"


def test_verifier_load_separates_entries_settled_and_skips_junk(tmp_path):
    path = _ledger_path(tmp_path)
    _append_jsonl(path, [
        _rec("open-1", outcome=None),
        _rec("settled-1", outcome=1, win=1),
        {"type": "halt_event", "halt_started_at": 0.0,
         "halt_reason": "x", "in_probe": False,
         "probe_outcomes_count": 0},
        {"not": "a market"},                      # no slug, no outcome -> skipped
    ])
    # truly invalid JSON last: _load aborts, and nothing follows it to lose
    with open(path, "a") as f:
        f.write("{not json\n")
    v = bs.CalibrationVerifier(path)
    assert set(v.entries) == {"open-1"}
    assert [r["slug"] for r in v.settled] == ["settled-1"]
    assert v.settled[0]["outcome"] == 1


def test_verifier_load_malformed_line_aborts_rest_of_ledger_pinned_gap(tmp_path):
    """Gap pinned: a single malformed JSON line makes _load abort the whole
    parse, silently dropping every later record (fail-open on a corrupt tail)."""
    path = _ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_rec("good-1", outcome=None)) + "\n"
        "{not json}\n"
        + json.dumps(_rec("good-2", outcome=None)) + "\n"
    )
    v = bs.CalibrationVerifier(path)
    assert "good-1" in v.entries
    assert "good-2" not in v.entries


def test_verifier_load_non_object_json_line_raises_pinned_gap(tmp_path):
    """Gap pinned: a line holding a valid JSON scalar (e.g. a string) makes
    _load raise AttributeError instead of skipping it - the ledger loader does
    not type-check records before rec.get("outcome")."""
    path = _ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_rec("good-1", outcome=None)) + "\n"
        + '"just-a-string"\n'   # valid JSON scalar -> rec.get on str
    )
    # the constructor walks the whole ledger, so the bad line surfaces there;
    # "good-1" is the first line and is parsed before the scalar is hit
    with pytest.raises(AttributeError):
        bs.CalibrationVerifier(path)


def test_record_entry_persists_and_returns_record(tmp_path):
    path = _ledger_path(tmp_path)
    v = bs.CalibrationVerifier(path)
    rec = v.record_entry(
        "mkt-1", "yes", entry_price=0.42, llm_prob=0.55,
        market_mid=0.44, model_win_prob=0.50, momentum_boosted_q=0.47,
        source="test",
    )
    assert rec["slug"] == "mkt-1"
    assert rec["side"] == "yes"
    assert rec["entry_price"] == 0.42
    assert rec["llm_prob"] == 0.55
    assert rec["market_mid"] == 0.44
    assert rec["model_win_prob"] == 0.50
    assert rec["momentum_boosted_q"] == 0.47
    assert rec["predicted_p"] == 0.55       # legacy mirror = llm_prob
    assert rec["outcome"] is None
    assert rec["source"] == "test"
    assert "T" in rec["opened_at"] and "+00:00" in rec["opened_at"]
    assert v.entries["mkt-1"] == rec
    lines = path.read_text().strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["slug"] == "mkt-1"


def test_record_entry_rejects_invalid_probabilities(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    bad = [True, False, float("nan"), float("inf"), 0.0009, 0.9991, "0.5", None]
    for i, bad_prob in enumerate(bad):
        with pytest.raises(ValueError):
            v.record_entry(
                f"bad-{i}", "yes", llm_prob=bad_prob,
                market_mid=0.5, model_win_prob=0.5,
                momentum_boosted_q=0.5,
            )
    assert v.entries == {}


def test_record_entry_rejects_non_numeric_entry_price(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    with pytest.raises(ValueError, match="entry_price must be numeric"):
        v.record_entry("m", "yes", entry_price="not-a-price",
                       llm_prob=0.5, market_mid=0.5,
                       model_win_prob=0.5, momentum_boosted_q=0.5)


def test_record_entry_accepts_none_entry_price(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    rec = v.record_entry("m2", "no", entry_price=None, llm_prob=0.5,
                         market_mid=0.5, model_win_prob=0.5,
                         momentum_boosted_q=0.5)
    assert rec["entry_price"] is None


def test_record_entry_legacy_kwargs_map_to_current_fields(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    rec = v.record_entry(
        "legacy-1", "yes", price_dollars=0.37, predicted_p=0.61, z=1.75,
        symbol="ETH", strike=3500.0, minutes_left=12.0, sigma=0.7,
    )
    assert rec["entry_price"] == 0.37
    assert rec["llm_prob"] == 0.61
    assert rec["predicted_p"] == 0.61
    assert rec["z"] == 1.75
    assert rec["symbol"] == "ETH"
    assert rec["strike"] == 3500.0
    assert rec["minutes_left"] == 12.0
    assert rec["sigma"] == 0.7


@pytest.mark.parametrize("side,outcome,expected_win", [
    ("yes", 1, 1),
    ("yes", 0, 0),
    ("no", 0, 1),
    ("no", 1, 0),
])
def test_reconcile_settlement_sets_win_by_side_outcome_parity(
        tmp_path, side, outcome, expected_win):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    v.record_entry("m", side, entry_price=0.5, llm_prob=0.5,
                   market_mid=0.5, model_win_prob=0.5,
                   momentum_boosted_q=0.5)
    done = v.reconcile_settlement("m", outcome)
    assert done is not None
    assert done["outcome"] == outcome
    assert done["win"] == expected_win
    assert "settled_at" in done
    assert "m" not in v.entries
    assert v.settled[-1]["slug"] == "m"


def test_reconcile_settlement_unknown_slug_and_idempotent(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    v.record_entry("m", "yes", entry_price=0.5, llm_prob=0.5,
                   market_mid=0.5, model_win_prob=0.5,
                   momentum_boosted_q=0.5)
    path = _ledger_path(tmp_path)
    assert v.reconcile_settlement("nope", 1) is None
    first = v.reconcile_settlement("m", 1)
    assert first is not None
    lines_after_first = len(path.read_text().splitlines())
    assert v.reconcile_settlement("m", 1) is None      # already settled
    assert len(path.read_text().splitlines()) == lines_after_first   # no duplicate row


def test_snapshot_metrics_per_source_and_empty_win_rate_by_z(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    for i in range(5):
        v.record_entry(f"m{i}", "yes", entry_price=0.5, llm_prob=0.6,
                       market_mid=0.6, model_win_prob=0.6,
                       momentum_boosted_q=0.6)
        v.reconcile_settlement(f"m{i}", 1)
    snap = v.snapshot()
    assert snap["n"] == 5
    assert snap["open_positions"] == 0
    assert snap["win_rate_by_z"] == []
    for src in ("llm_prob", "market_mid", "model_win_prob",
                "momentum_boosted_q"):
        assert src in snap
        s = snap[src]
        assert s["n"] == 5
        assert s["brier"] == bs.brier_score([0.6] * 5, [1] * 5)
        assert s["brier"] == pytest.approx(0.16)
        assert s["ece"] == bs.expected_calibration_error([0.6] * 5, [1] * 5)
        assert s["overall_win_rate"] == 1.0
        assert s["mean_predicted"] == 0.6
        assert len(s["calibration_bins"]) > 0


def test_snapshot_missing_source_key_raises_keyerror_pinned_gap(tmp_path):
    """Gap pinned: live snapshot() indexes r[src] directly, so a ledger record
    predating the four-probability API (missing one source key) raises KeyError
    instead of skipping it."""
    path = _ledger_path(tmp_path)
    old = _rec("old-1", outcome=1, win=1)
    old.pop("momentum_boosted_q")
    _append_jsonl(path, [old])
    v = bs.CalibrationVerifier(path)
    with pytest.raises(KeyError):
        v.snapshot()


def test_should_halt_no_data_false(tmp_path):
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    halt, reason = v.should_halt()
    assert halt is False
    assert reason == "no settled data yet"


def test_should_halt_with_settled_data_raises_keyerror_pinned_gap(tmp_path):
    """Gap pinned: should_halt reads snap['brier'] but snapshot() has no
    top-level brier key, so any settled data raises KeyError and the risk
    guard never returns a verdict."""
    v = bs.CalibrationVerifier(_ledger_path(tmp_path))
    v.record_entry("m", "yes", entry_price=0.5, llm_prob=0.5,
                   market_mid=0.5, model_win_prob=0.5,
                   momentum_boosted_q=0.5)
    v.reconcile_settlement("m", 0)
    with pytest.raises(KeyError, match="brier"):
        v.should_halt()


# ---------------------------------------------------------------------------
# RollingCalibrationMonitor (helpers + rolling snapshot)
# ---------------------------------------------------------------------------

def test_wilson_lower_bound_known_value_and_zero():
    assert bs.RollingCalibrationMonitor._wilson_lower_bound(0, 0, 1.645) == 0.0
    wins, n, z = 9, 10, 1.645
    phat = wins / n
    denom = 1.0 + z * z / n
    center = phat + z * z / (2.0 * n)
    radius = z * math.sqrt(phat * (1.0 - phat) / n + z * z / (4.0 * n * n)) / denom
    expected = (center - radius) / denom
    assert bs.RollingCalibrationMonitor._wilson_lower_bound(wins, n, z) == pytest.approx(expected)


def test_halt_expired_boundaries(tmp_path):
    m = bs.RollingCalibrationMonitor(_ledger_path(tmp_path))
    m.CAL_HALT_MINUTES = 60
    assert m._halt_expired(1000.0) is False
    m.halt_started_at = 1000.0 - 59 * 60
    assert m._halt_expired(1000.0) is False
    m.halt_started_at = 1000.0 - 61 * 60
    assert m._halt_expired(1000.0) is True


def test_snapshot_rolling_empty_message_and_populated_shape(tmp_path):
    empty = bs.RollingCalibrationMonitor(_ledger_path(tmp_path))
    assert empty.snapshot_rolling() == {"n": 0, "message": "no settled contracts yet"}

    path = _ledger_path(tmp_path)
    recs = []
    for i in range(4):
        recs.append(_rec(f"r{i}", p=0.60, outcome=1, win=1, entry_price=0.55))
        recs.append(_rec(f"s{i}", p=0.60, outcome=0, win=0, entry_price=0.55))
    _append_jsonl(path, recs)
    m = bs.RollingCalibrationMonitor(path)
    snap = m.snapshot_rolling()
    assert snap["n"] == 8
    assert snap["rolling_brier"] == pytest.approx(
        bs.brier_score([0.60] * 8, [1, 0] * 4))
    assert snap["ece"] == bs.expected_calibration_error([0.60] * 8, [1, 0] * 4)
    assert snap["trailing_20_n"] == 8
    assert snap["trailing_20_win_rate"] == 0.5
    assert snap["price_band_92_99c"] is None
    assert snap["overall_win_rate"] == 0.5
    assert snap["mean_predicted"] == 0.60
    assert snap["open_positions"] == 0
    assert snap["brier_drift"] is None          # first snapshot has no baseline
    second = m.snapshot_rolling()
    assert second["brier_drift"] == 0.0


def test_probe_outcome_settled_increments_only_in_probe(tmp_path):
    m = bs.RollingCalibrationMonitor(_ledger_path(tmp_path))
    m.probe_outcome_settled()                       # not in probe: no-op
    assert m.probe_outcomes_count == 0
    m.in_probe = True
    m.probe_outcome_settled()
    assert m.probe_outcomes_count == 1
    lines = Path(_ledger_path(tmp_path)).read_text().strip().splitlines()
    assert json.loads(lines[-1])["type"] == "halt_event"
    assert json.loads(lines[-1])["probe_outcomes_count"] == 1


def test_shadow_log_candidate_appends_entry(tmp_path):
    m = bs.RollingCalibrationMonitor(_ledger_path(tmp_path))
    m.shadow_log_candidate("m1", "yes", 0.43, 0.52, 1.4, "calibration halted")
    assert len(m.shadow_log) == 1
    e = m.shadow_log[0]
    assert e["slug"] == "m1" and e["side"] == "yes"
    assert e["price"] == 0.43 and e["predicted_p"] == 0.52
    assert e["z"] == 1.4 and e["reason"] == "calibration halted"
    assert "logged_at" in e


def test_circuit_breaker_no_data_and_within_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(bs.config, "CAL_BRIER_MIN_SAMPLES", 20)
    monkeypatch.setattr(bs.config, "CAL_WR_MIN_SAMPLES", 30)
    m = bs.RollingCalibrationMonitor(_ledger_path(tmp_path))
    assert m.circuit_breaker() == (False, "no settled data yet", False)

    path = _ledger_path(tmp_path)
    recs = []
    for i in range(3):
        recs.append(_rec(f"ok{i}", p=0.60, outcome=1, win=1, entry_price=0.5))
    _append_jsonl(path, recs)
    m2 = bs.RollingCalibrationMonitor(path)
    halt, reason, probe = m2.circuit_breaker()
    assert (halt, probe) == (False, False)
    assert reason == "calibration within limits"


def test_circuit_breaker_trips_on_brier_with_enough_samples(tmp_path, monkeypatch):
    monkeypatch.setattr(bs.config, "CAL_BRIER_MIN_SAMPLES", 20)
    path = _ledger_path(tmp_path)
    recs = []
    for i in range(25):
        recs.append(_rec(f"bad{i}", p=0.90, outcome=0, win=0, entry_price=0.5))
    _append_jsonl(path, recs)
    m = bs.RollingCalibrationMonitor(path)
    halt, reason, probe = m.circuit_breaker()
    assert halt is True
    assert probe is False
    assert "rolling Brier" in reason
    assert m.halt_started_at is not None
    assert m.halt_reason == reason
    lines = Path(_ledger_path(tmp_path)).read_text().strip().splitlines()
    assert json.loads(lines[-1])["type"] == "halt_event"


# ---------------------------------------------------------------------------
# AdaptiveVolatilityScaler
# ---------------------------------------------------------------------------

def test_scaler_identity_before_reference_and_none_brier():
    s = bs.AdaptiveVolatilityScaler()
    assert s.reference_brier is None
    assert s.scale(None) == (1.0, 0.80, 1.80, None)
    assert s.scale(0.12)[0] == 1.0            # first call sets reference, no drift
    assert s.reference_brier == 0.12


def test_scaler_update_reference_keeps_first_value():
    s = bs.AdaptiveVolatilityScaler()
    s.update_reference(0.10)
    s.update_reference(0.50)
    assert s.reference_brier == 0.10


def test_scaler_scale_up_and_down_clamped_and_hurdle_widens_only_up():
    s = bs.AdaptiveVolatilityScaler(base_sigma=0.8, base_min_z=1.8, gain=2.0,
                                   scale_min=0.5, scale_max=2.0,
                                   z_hurdle_max=2.5)
    s.update_reference(0.10)
    scale_up, sig_up, z_up, drift_up = s.scale(0.20)     # drift +1.0 clamped
    assert drift_up == 1.0
    assert scale_up == 2.0
    assert sig_up == 1.6
    assert z_up == pytest.approx(1.8 * min(2.5 / 1.8, 1.0 + 2.0 * 1.0))

    scale_dn, sig_dn, z_dn, drift_dn = s.scale(0.05)     # drift -0.5
    assert drift_dn == -0.5
    assert scale_dn == 0.5                              # 1+2*-0.5=0 -> clamped at scale_min
    assert sig_dn == 0.4
    assert z_dn == 1.8                                    # never narrows


# ---------------------------------------------------------------------------
# demo_dataset
# ---------------------------------------------------------------------------

def test_demo_dataset_writes_csv_and_roundtrips_through_load_realized(tmp_path):
    path = bs.demo_dataset(str(tmp_path / "demo.csv"), n=200, seed=7)
    assert Path(path).exists()
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 200
    assert list(rows[0]) == CSV_FIELDS
    loaded = bs.load_realized(path)
    assert len(loaded) == 200
    assert all(r["p"] is not None and r["z"] is not None for r in loaded)


def test_demo_dataset_deterministic_for_same_seed(tmp_path):
    a = bs.demo_dataset(str(tmp_path / "a.csv"), n=50, seed=7)
    b = bs.demo_dataset(str(tmp_path / "b.csv"), n=50, seed=7)
    assert Path(a).read_text() == Path(b).read_text()


def test_demo_dataset_custom_n(tmp_path):
    path = bs.demo_dataset(str(tmp_path / "d.csv"), n=37, seed=3)
    with open(path, newline="") as f:
        assert len(list(csv.DictReader(f))) == 37