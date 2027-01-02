#!/usr/bin/env python3
"""
GAP109-16: DRY-only edge audit of scripts/basis_validation.py.

No existing test file covers this module. New coverage (gaps):
  * pctl: empty list (IndexError), pct=0 (min), pct=100 (max),
    single value, negative pct (Python negative index wrap),
    pct > 100 (clamps to max), huge/tiny values
  * get_contract_p: empty file, no matching ticker, no quote before
    close_ts, missing yes_bid/yes_ask fields (KeyError), normal mid
  * fetch_binance_spot: non-200 status, empty data array, missing close
    price index, network exception -> None, valid 200 -> close price
  * main: all source_b None (all skip, exit 0), sanity violation
    (|basis_bps| >= 200, exit 1), all pass (exit 0)

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import json
import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import basis_validation as bv  # noqa: E402


class _Resp:
    """Fake requests.Response."""

    def __init__(self, status_code, json_data, raise_for_status=None):
        self.status_code = status_code
        self._json = json_data
        self._raise = raise_for_status

    def raise_for_status(self):
        if self._raise:
            raise self._raise

    def json(self):
        return self._json


# ---------------------------------------------------------------------------
# pctl edge cases
# ---------------------------------------------------------------------------


class TestPctlEdgeCases:
    def test_pctl_empty_list_raises(self):
        """Empty list -> IndexError (s[-1] on empty)."""
        with pytest.raises(IndexError):
            bv.pctl([], 50)

    def test_pctl_pct_zero_returns_min(self):
        """pct=0 -> idx=0 -> min."""
        assert bv.pctl([3, 1, 2], 0) == 1

    def test_pctl_pct_100_returns_max(self):
        """pct=100 -> clamps to last index -> max."""
        assert bv.pctl([3, 1, 2], 100) == 3

    def test_pctl_single_value(self):
        """Single element returns that element for any pct."""
        assert bv.pctl([42], 0) == 42
        assert bv.pctl([42], 50) == 42
        assert bv.pctl([42], 100) == 42

    def test_pctl_negative_pct_wraps(self):
        """Negative pct -> negative index (Python wrap)."""
        # idx = int(3 * -50 / 100) = int(-1.5) = -1 -> min(-1, 2) = -1 -> s[-1]
        assert bv.pctl([10, 20, 30], -50) == 30

    def test_pctl_pct_over_100_clamps_to_max(self):
        """pct>100 -> idx beyond end -> min clamps to last index."""
        assert bv.pctl([10, 20, 30], 200) == 30

    def test_pctl_huge_values(self):
        """Huge floats handled: median of [0.0, 1e-12, 1e12] is 1e-12."""
        assert bv.pctl([1e12, 1e-12, 0.0], 50) == 1e-12

    def test_pctl_tiny_values(self):
        """Tiny floats handled."""
        assert bv.pctl([1e-12, 2e-12, 3e-12], 100) == 3e-12

    def test_pctl_unsorted_input(self):
        """pctl sorts internally; input order irrelevant."""
        assert bv.pctl([9, 1, 5], 50) == 5


# ---------------------------------------------------------------------------
# get_contract_p edge cases
# ---------------------------------------------------------------------------


class TestGetContractPEdgeCases:
    def _write_jsonl(self, tmp_path, name, records):
        p = tmp_path / name
        p.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        return str(p)

    def test_get_contract_p_empty_file(self, tmp_path):
        path = self._write_jsonl(tmp_path, "empty.jsonl", [])
        assert bv.get_contract_p("KXBTC15M", 1000, path) is None

    def test_get_contract_p_no_matching_ticker(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "no_match.jsonl",
            [{"record_type": "quote", "ticker": "KXETH15M", "close_ts": 500,
              "yes_bid": 40, "yes_ask": 42}],
        )
        assert bv.get_contract_p("KXBTC15M", 1000, path) is None

    def test_get_contract_p_no_quote_before_close_ts(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "after.jsonl",
            [{"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 2000,
              "yes_bid": 40, "yes_ask": 42}],
        )
        # close_ts=1000, only quote is at 2000 (>1000) -> None
        assert bv.get_contract_p("KXBTC15M", 1000, path) is None

    def test_get_contract_p_missing_yes_bid_raises(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "missing_bid.jsonl",
            [{"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 500,
              "yes_ask": 42}],
        )
        with pytest.raises(KeyError):
            bv.get_contract_p("KXBTC15M", 1000, path)

    def test_get_contract_p_missing_yes_ask_raises(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "missing_ask.jsonl",
            [{"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 500,
              "yes_bid": 40}],
        )
        with pytest.raises(KeyError):
            bv.get_contract_p("KXBTC15M", 1000, path)

    def test_get_contract_p_returns_mid(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "mid.jsonl",
            [{"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 500,
              "yes_bid": 40, "yes_ask": 42}],
        )
        assert bv.get_contract_p("KXBTC15M", 1000, path) == 41.0

    def test_get_contract_p_picks_latest_before_close_ts(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "latest.jsonl",
            [
                {"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 500,
                 "yes_bid": 40, "yes_ask": 42},
                {"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 900,
                 "yes_bid": 48, "yes_ask": 52},
            ],
        )
        assert bv.get_contract_p("KXBTC15M", 1000, path) == 50.0

    def test_get_contract_p_skips_settlement_records(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "settle_skipped.jsonl",
            [
                {"record_type": "settlement", "ticker": "KXBTC15M", "close_ts": 500},
                {"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 800,
                 "yes_bid": 30, "yes_ask": 34},
            ],
        )
        assert bv.get_contract_p("KXBTC15M", 1000, path) == 32.0

    def test_get_contract_p_non_finite_values(self, tmp_path):
        path = self._write_jsonl(
            tmp_path, "nonfinite.jsonl",
            [{"record_type": "quote", "ticker": "KXBTC15M", "close_ts": 500,
              "yes_bid": float("inf"), "yes_ask": float("inf")}],
        )
        assert math.isinf(bv.get_contract_p("KXBTC15M", 1000, path))


# ---------------------------------------------------------------------------
# fetch_binance_spot edge cases
# ---------------------------------------------------------------------------


class TestFetchBinanceSpotEdgeCases:
    def test_fetch_binance_spot_non_200(self):
        with patch.object(bv.requests, "get", return_value=_Resp(500, None)):
            assert bv.fetch_binance_spot("BTCUSDT", 1000) is None

    def test_fetch_binance_spot_empty_data(self):
        with patch.object(bv.requests, "get", return_value=_Resp(200, [])):
            assert bv.fetch_binance_spot("BTCUSDT", 1000) is None

    def test_fetch_binance_spot_missing_close_index(self):
        # kline row too short -> IndexError caught -> None
        with patch.object(bv.requests, "get",
                          return_value=_Resp(200, [[1, 2, 3, 4]])):
            assert bv.fetch_binance_spot("BTCUSDT", 1000) is None

    def test_fetch_binance_spot_network_exception(self):
        with patch.object(bv.requests, "get", side_effect=OSError("dns fail")):
            assert bv.fetch_binance_spot("BTCUSDT", 1000) is None

    def test_fetch_binance_spot_valid(self):
        with patch.object(bv.requests, "get",
                          return_value=_Resp(200, [[1, 2, 3, 4, 50123.45]])):
            assert bv.fetch_binance_spot("BTCUSDT", 1000) == 50123.45

    def test_fetch_binance_spot_params(self):
        captured = {}
        def fake_get(url, params, timeout):
            captured.update(params)
            return _Resp(200, [[1, 2, 3, 4, 100.0]])
        with patch.object(bv.requests, "get", side_effect=fake_get):
            bv.fetch_binance_spot("ETHUSDT", 1234567)
            assert captured["symbol"] == "ETHUSDT"
            assert captured["interval"] == "1m"
            assert captured["endTime"] == 1234566
            assert captured["limit"] == 1


# ---------------------------------------------------------------------------
# main edge cases
# ---------------------------------------------------------------------------


class TestMainEdgeCases:
    def _settlement_record(self, ticker, close_ts, expiration_value):
        return {"record_type": "settlement", "ticker": ticker,
                "close_ts": close_ts, "expiration_value": expiration_value}

    def test_main_all_source_b_none_exit_0(self, tmp_path, capsys):
        path = tmp_path / "settle.jsonl"
        path.write_text(json.dumps(self._settlement_record(
            "KXBTC15M", 1000, 100.0)) + "\n", encoding="utf-8")
        with patch.object(bv, "TODAY_JSONL", str(path)), \
             patch.object(bv, "fetch_binance_spot", return_value=None):
            with pytest.raises(SystemExit) as exc:
                bv.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "SKIP" in out

    def test_main_sanity_violation_exit_1(self, tmp_path, capsys):
        # source_a=100, source_b=150 -> basis_usd=50 -> basis_bps=5000 >= 200
        path = tmp_path / "settle.jsonl"
        path.write_text(json.dumps(self._settlement_record(
            "KXBTC15M", 1000, 100.0)) + "\n", encoding="utf-8")
        with patch.object(bv, "TODAY_JSONL", str(path)), \
             patch.object(bv, "fetch_binance_spot", return_value=150.0), \
             patch.object(bv, "get_contract_p", return_value=0.5):
            with pytest.raises(SystemExit) as exc:
                bv.main()
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "excluded" in out

    def test_main_all_pass_exit_0(self, tmp_path, capsys):
        path = tmp_path / "settle.jsonl"
        path.write_text(json.dumps(self._settlement_record(
            "KXBTC15M", 1000, 100.0)) + "\n", encoding="utf-8")
        with patch.object(bv, "TODAY_JSONL", str(path)), \
             patch.object(bv, "fetch_binance_spot", return_value=100.5), \
             patch.object(bv, "get_contract_p", return_value=0.5):
            with pytest.raises(SystemExit) as exc:
                bv.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "PASS" in out

    def test_main_multiple_assets_summary(self, tmp_path, capsys):
        path = tmp_path / "settle.jsonl"
        path.write_text(
            json.dumps(self._settlement_record("KXBTC15M", 1000, 100.0)) + "\n"
            + json.dumps(self._settlement_record("KXETH15M", 1000, 200.0)) + "\n",
            encoding="utf-8",
        )
        with patch.object(bv, "TODAY_JSONL", str(path)), \
             patch.object(bv, "fetch_binance_spot", side_effect=lambda sym, ts: 100.5 if sym == "BTCUSDT" else 200.5), \
             patch.object(bv, "get_contract_p", return_value=0.5):
            with pytest.raises(SystemExit) as exc:
                bv.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "CROSS-ASSET SUMMARY" in out
        assert "BTC" in out and "ETH" in out
