#!/usr/bin/env python3
"""GAP113-12 DEEP edge audit of scripts/basis_validation.py (210 lines).

Existing coverage this pass builds on (all green):
  GAP109-16 (the only prior suite): pctl empty/0/100/single/negative-wrap on
  3 elements/>100 clamp/huge/tiny/unsorted; get_contract_p empty file, no
  matching ticker, no quote before close_ts, missing yes_bid/yes_ask KeyError,
  mid, latest-before-close, skips settlement records, non-finite inf; and
  fetch_binance_spot non-200/empty data/short row/network exception/valid/
  params; plus main all-source_b None exit 0, a sanity violation exit 1,
  all pass exit 0, and a multi-asset summary.

Gaps this pass FILLS (each pins current behaviour; where the code has no
validation the test records the gap rather than pretending it is safe):

  G1 pctl negative pct is a truncation-based index wrap with no validation and
     the result depends on the magnitude/length: on 10 values pct=-10 returns
     the last element, -100 and -101 both return the first (int truncates
     toward zero), and -200 raises IndexError. GAP109-16 pinned only -50 on
     3 elements, not this boundary set.
  G2 pctl with a nan in the input returns nan (sorted placement leaks the
     non-finite value into the percentile; no isfinite guard).
  G3 get_contract_p has no input validation: a quote record missing close_ts
     raises KeyError, a malformed JSON line raises JSONDecodeError, a non-dict
     JSON line raises AttributeError, and a string close_ts raises TypeError
     on the <= comparison - each escapes instead of being skipped/rejected.
  G4 fetch_binance_spot builds its params dict (endTime = close_ts_ms - 1)
     BEFORE the try block, so a string close_ts_ms raises TypeError out of
     the function uncaught, while a non-numeric close string is caught inside
     and returns None - the two failure classes are asymmetric.
  G5 main with expiration_value == 0 crashes with TypeError in the
     basis_bps .2f format string (None is formatted) instead of excluding
     cleanly; the basis_bps is-not-None guard exists for buffer_c/sanity_ok
     but not for the print.
  G6 main with a settlement missing expiration_value raises KeyError; a
     settlement missing ticker is silently dropped (0 records, exit 0, no
     warning); a missing TODAY_JSONL raises FileNotFoundError uncaught.

Pure/mocked fixtures (tmp_path JSONL, patched requests/TODAY_JSONL/fetch/
get_contract_p), no live network/keys/services, ASCII only, no production
edits. Characterization tests for known gaps: if a future change validates,
clamps, or fails closed, update the affected test to the safe behavior
rather than deleting it.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import basis_validation as bv  # noqa: E402


def _write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return str(path)


# --- G1/G2: pctl negative-pct truncation and non-finite input ----------------

def test_pctl_negative_pct_truncation_endpoints_depend_on_magnitude():
    """Gap: negative pct is an unvalidated truncated index; on 10 sorted
    values -10 returns the last element, -100 and -101 both return the first
    (int truncates toward zero), and -200 raises IndexError. GAP109-16 pinned
    only -50 on 3 elements."""
    vals = list(range(1, 11))
    assert bv.pctl(vals, -10) == 10
    assert bv.pctl(vals, -100) == 1
    assert bv.pctl(vals, -101) == 1
    with pytest.raises(IndexError):
        bv.pctl(vals, -200)


@pytest.mark.parametrize("pct,exc", [
    (float("nan"), ValueError),
    (float("inf"), OverflowError),
    (None, TypeError),
    ("50", TypeError),
])
def test_pctl_non_finite_or_non_numeric_pct_raises(pct, exc):
    """Gap: pct=None/nan/inf/str raise uncaught ValueError/OverflowError/
    TypeError from the int()/arithmetic; there is no numeric coercion or
    validation."""
    with pytest.raises(exc):
        bv.pctl([1.0, 2.0, 3.0], pct)


def test_pctl_nan_in_values_propagates_nan():
    """Gap: a nan in the input is not filtered; sorted placement returns nan
    as the percentile (no isfinite guard)."""
    assert math.isnan(bv.pctl([1.0, float("nan"), 3.0], 50))


# --- G3: get_contract_p unguarded malformed inputs ----------------------------

def _quote_path(tmp_path, rows):
    return _write(tmp_path / "s.jsonl", rows)


def test_get_contract_p_quote_missing_close_ts_raises_key_error(tmp_path):
    """Gap: a quote record without close_ts raises KeyError on the comparison;
    it is not skipped."""
    p = _quote_path(tmp_path, [{"record_type": "quote", "ticker": "KXBTC15M",
                               "yes_bid": 40, "yes_ask": 42}])
    with pytest.raises(KeyError):
        bv.get_contract_p("KXBTC15M", 1000, p)


def test_get_contract_p_malformed_json_line_raises_json_decode_error(tmp_path):
    """Gap: a malformed JSON line raises JSONDecodeError uncaught (no skip)."""
    p = tmp_path / "s.jsonl"
    p.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        bv.get_contract_p("KXBTC15M", 1000, str(p))


def test_get_contract_p_non_dict_json_line_raises_attribute_error(tmp_path):
    """Gap: a valid JSON non-dict line (e.g. a list) raises AttributeError on
    .get instead of being skipped."""
    p = tmp_path / "s.jsonl"
    p.write_text("[1,2,3]\n", encoding="utf-8")
    with pytest.raises(AttributeError):
        bv.get_contract_p("KXBTC15M", 1000, str(p))


def test_get_contract_p_close_ts_string_raises_type_error(tmp_path):
    """Gap: a string close_ts raises TypeError on the int <= str comparison;
    there is no coercion or rejection."""
    p = _quote_path(tmp_path, [{"record_type": "quote", "ticker": "KXBTC15M",
                               "close_ts": 500, "yes_bid": 40,
                               "yes_ask": 42}])
    with pytest.raises(TypeError):
        bv.get_contract_p("KXBTC15M", "1000", p)


def test_get_contract_p_inverted_quote_mid_not_validated(tmp_path):
    """Characterization: an inverted quote (bid > ask) still returns the plain
    mid (50.0) with no bid<=ask sanity check."""
    p = _quote_path(tmp_path, [{"record_type": "quote", "ticker": "KXBTC15M",
                               "close_ts": 500, "yes_bid": 60,
                               "yes_ask": 40}])
    assert bv.get_contract_p("KXBTC15M", 1000, p) == 50.0


# --- G4: fetch_binance_spot asymmetric error handling --------------------------

class _Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


def test_fetch_binance_spot_close_ts_string_raises_type_error():
    """Gap: the params dict (endTime = close_ts_ms - 1) is built before the
    try, so a string close_ts_ms raises TypeError uncaught; a non-numeric close
    string is caught inside and returns None (asymmetric)."""
    with patch.object(bv.requests, "get",
                      return_value=_Resp([[1, 2, 3, 4, 100.0]])):
        with pytest.raises(TypeError):
            bv.fetch_binance_spot("BTCUSDT", "1000")


def test_fetch_binance_spot_non_numeric_close_returns_none():
    """Contrast: a non-numeric close string is caught inside the try and
    returns None (the WARN path), unlike the unguarded close_ts_ms TypeError."""
    with patch.object(bv.requests, "get",
                      return_value=_Resp([[1, 2, 3, 4, "abc"]])):
        assert bv.fetch_binance_spot("BTCUSDT", 1000) is None


# --- G5/G6: main zero/negative-ish inputs and malformed settlement records ------

def _settlement(ticker, close_ts, expiration_value):
    return {"record_type": "settlement", "ticker": ticker,
            "close_ts": close_ts, "expiration_value": expiration_value}


def test_main_zero_expiration_value_crashes_in_basis_bps_format(tmp_path):
    """Gap: with expiration_value == 0, basis_bps is None but the print uses
    {basis_bps:.2f}, so main crashes with TypeError instead of excluding the
    window cleanly; the None guard covers buffer_c/sanity_ok only."""
    p = tmp_path / "s.jsonl"
    _write(p, [_settlement("KXBTC15M", 1000, 0)])
    with patch.object(bv, "TODAY_JSONL", str(p)), \
         patch.object(bv, "fetch_binance_spot", return_value=100.0), \
         patch.object(bv, "get_contract_p", return_value=0.5):
        with pytest.raises(TypeError):
            bv.main()


def test_main_missing_expiration_value_raises_key_error(tmp_path):
    """Gap: a settlement record missing expiration_value raises KeyError
    uncaught (no field validation)."""
    p = tmp_path / "s.jsonl"
    p.write_text(json.dumps({"record_type": "settlement", "ticker": "KXBTC15M",
                            "close_ts": 1000}) + "\n", encoding="utf-8")
    with patch.object(bv, "TODAY_JSONL", str(p)), \
         patch.object(bv, "fetch_binance_spot", return_value=100.0), \
         patch.object(bv, "get_contract_p", return_value=0.5):
        with pytest.raises(KeyError):
            bv.main()


def test_main_tickerless_settlement_is_silently_dropped_exit_0(tmp_path, capsys):
    """Gap: a settlement with no ticker matches no asset and is silently
    dropped - the run reports 0 records and exits 0 with no warning."""
    p = tmp_path / "s.jsonl"
    _write(p, [{"record_type": "settlement", "close_ts": 1000,
                "expiration_value": 100.0}])
    with patch.object(bv, "TODAY_JSONL", str(p)), \
         patch.object(bv, "fetch_binance_spot", return_value=100.0), \
         patch.object(bv, "get_contract_p", return_value=0.5):
        with pytest.raises(SystemExit) as exc:
            bv.main()
    assert exc.value.code == 0
    assert "All 0 windows passed" in capsys.readouterr().out


def test_main_missing_settlement_file_raises_file_not_found(tmp_path):
    """Gap: a missing TODAY_JSONL raises FileNotFoundError uncaught (no clean
    error/exit path)."""
    with patch.object(bv, "TODAY_JSONL", str(tmp_path / "nope.jsonl")):
        with pytest.raises(FileNotFoundError):
            bv.main()