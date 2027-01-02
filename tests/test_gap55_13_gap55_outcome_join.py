"""Tests for tools/outcome_join.py (GAP55-13).

Verifies outcome_join: join key matching, missing/unmatched rows, pure fixtures.
Target scope: tools/outcome_join.py.

Pure fixtures, no live network/keys/services.
"""
import json
import math
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import outcome_join as oj


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _gate_row(ticker="KXBTC15M", side="yes", price_cents=70, fee=0.01,
              decision="allow", ts="2026-12-04T10:00:00Z",
              close_ts="2026-12-04T10:15:00Z", entry_price_cents=None):
    r = {
        "ticker": ticker,
        "side": side,
        "entry_price_cents": price_cents if entry_price_cents is None else entry_price_cents,
        "fee": fee,
        "decision": decision,
        "ts": ts,
        "close_time": close_ts,
    }
    return r


def _book_rec(ts=1000, yes_bid=68.0, yes_ask=72.0):
    return {"ts": ts, "yes_bid": yes_bid, "yes_ask": yes_ask}


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_min_n_for_significance(self):
        assert oj.MIN_N_FOR_SIGNIFICANCE == 30

    def test_bootstrap_resamples(self):
        assert oj.BOOTSTRAP_RESAMPLES == 2000

    def test_bootstrap_seed(self):
        assert oj.BOOTSTRAP_SEED == 20261205

    def test_enumerated_families(self):
        assert oj.ENUMERATED_FAMILIES == 12

    def test_band_ladder(self):
        assert oj.BAND_LADDER_C == ((0, 50), (50, 60), (60, 70), (70, 80),
                                  (80, 85), (85, 98), (98, 101))


# ---------------------------------------------------------------------------
# band_of_cents tests
# ---------------------------------------------------------------------------

class TestBandOfCents:
    def test_band_0_50(self):
        # hi - lo = 50 > 1, so format is "lo-hic"
        assert oj.band_of_cents(0) == "0-50c"
        assert oj.band_of_cents(25) == "0-50c"
        assert oj.band_of_cents(49) == "0-50c"

    def test_band_50_60(self):
        assert oj.band_of_cents(50) == "50-60c"
        assert oj.band_of_cents(55) == "50-60c"
        assert oj.band_of_cents(59) == "50-60c"

    def test_band_60_70(self):
        assert oj.band_of_cents(60) == "60-70c"
        assert oj.band_of_cents(65) == "60-70c"
        assert oj.band_of_cents(69) == "60-70c"

    def test_band_70_80(self):
        assert oj.band_of_cents(70) == "70-80c"
        assert oj.band_of_cents(75) == "70-80c"
        assert oj.band_of_cents(79) == "70-80c"

    def test_band_80_85(self):
        assert oj.band_of_cents(80) == "80-85c"
        assert oj.band_of_cents(82) == "80-85c"
        assert oj.band_of_cents(84) == "80-85c"

    def test_band_85_98(self):
        assert oj.band_of_cents(85) == "85-98c"
        assert oj.band_of_cents(90) == "85-98c"
        assert oj.band_of_cents(97) == "85-98c"

    def test_band_98_101(self):
        assert oj.band_of_cents(98) == "98-101c"
        assert oj.band_of_cents(99) == "98-101c"
        assert oj.band_of_cents(100) == "98-101c"

    def test_out_of_range(self):
        assert oj.band_of_cents(-1) == "out-of-range"
        assert oj.band_of_cents(101) == "out-of-range"
        assert oj.band_of_cents(200) == "out-of-range"


# ---------------------------------------------------------------------------
# load_gate_rows tests
# ---------------------------------------------------------------------------

class TestLoadGateRows:
    def test_nonexistent_path_returns_error(self, tmp_path):
        missing = tmp_path / "nonexistent.jsonl"
        rows, info = oj.load_gate_rows(missing)
        assert rows == []
        assert info["error"] == "gate_log_missing"
        assert "does not exist" in info["detail"]

    def test_reads_valid_rows(self, tmp_path):
        p = tmp_path / "gates.jsonl"
        p.write_text(
            '{"ticker": "KXBTC15M", "side": "yes", "entry_price_cents": 70, "fee": 0.01, "decision": "allow", "ts": "2026-12-04T10:00:00Z", "close_time": "2026-12-04T10:15:00Z"}\n'
            '{"ticker": "KXETH15M", "side": "no", "entry_price_cents": 30, "fee": 0.01, "decision": "block", "ts": "2026-12-04T10:01:00Z", "close_time": "2026-12-04T10:16:00Z"}\n'
        )
        rows, info = oj.load_gate_rows(p)
        assert len(rows) == 2
        assert rows[0]["ticker"] == "KXBTC15M"
        assert rows[1]["ticker"] == "KXETH15M"
        assert info["unparseable_lines"] == 0

    def test_skips_malformed_lines(self, tmp_path):
        p = tmp_path / "gates.jsonl"
        p.write_text(
            '{"ticker": "KXBTC15M", "side": "yes"}\n'
            'not json at all\n'
            '{"ticker": "KXETH15M", "side": "no"}\n'
        )
        rows, info = oj.load_gate_rows(p)
        assert len(rows) == 2
        assert info["unparseable_lines"] == 1

    def test_empty_file(self, tmp_path):
        p = tmp_path / "gates.jsonl"
        p.write_text("")
        rows, info = oj.load_gate_rows(p)
        assert rows == []
        assert info["unparseable_lines"] == 0


# ---------------------------------------------------------------------------
# fetch_results tests
# ---------------------------------------------------------------------------

class TestFetchResults:
    def test_empty_tickers(self, tmp_path):
        cp = tmp_path / "cache.json"
        cp.write_text("{}")
        out, info = oj.fetch_results([], cp)
        assert out == {}
        assert info["requested"] == 0

    def test_from_cache(self, tmp_path):
        cp = tmp_path / "cache.json"
        cp.write_text(json.dumps({"KXBTC15M": "yes"}))
        # Patch sys.modules['kalshi_client'] so fetch_results' import gets our fake
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            out, info = oj.fetch_results(["KXBTC15M"], cp)
            assert out == {"KXBTC15M": "yes"}
            assert info["from_cache"] == 1
            assert info["fetched"] == 0

    def test_skips_empty_ticker(self, tmp_path):
        cp = tmp_path / "cache.json"
        cp.write_text("{}")
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            out, info = oj.fetch_results(["", "KXBTC15M"], cp)
            assert "" not in out
            assert info["requested"] == 2  # set(["", "KXBTC15M"]) has 2 elements

    def test_not_finalized_skipped(self, tmp_path):
        cp = tmp_path / "cache.json"
        cp.write_text("{}")
        mock_client = MagicMock()
        mock_client.get_market.return_value = {"result": "open"}
        fake_kc = MagicMock()
        fake_kc.KalshiClient.return_value = mock_client
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            out, info = oj.fetch_results(["KXBTC15M"], cp)
            assert out == {}
            assert info["not_finalized"] == 1
            assert info["errors"] == 0

    def test_fetch_error_skipped(self, tmp_path):
        cp = tmp_path / "cache.json"
        cp.write_text("{}")
        mock_client = MagicMock()
        mock_client.get_market.side_effect = Exception("network down")
        fake_kc = MagicMock()
        fake_kc.KalshiClient.return_value = mock_client
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            out, info = oj.fetch_results(["KXBTC15M"], cp)
            assert out == {}
            assert info["errors"] == 1


# ---------------------------------------------------------------------------
# _band_stats tests
# ---------------------------------------------------------------------------

class TestBandStats:
    def test_empty_rows(self):
        st = oj._band_stats([])
        assert st == {"n": 0}

    def test_all_win(self):
        rows = [{"_win": True, "_cost": 0.70},
                {"_win": True, "_cost": 0.70},
                {"_win": True, "_cost": 0.70}]
        st = oj._band_stats(rows)
        assert st["n"] == 3
        assert st["win_rate"] == 1.0
        assert st["verdict"] == "too_few_rows_n=3"  # n < 30

    def test_all_loss(self):
        rows = [{"_win": False, "_cost": 0.70},
                {"_win": False, "_cost": 0.70}]
        st = oj._band_stats(rows)
        assert st["n"] == 2
        assert st["win_rate"] == 0.0

    def test_significant_when_enough_and_z_high(self):
        rows = [{"_win": True, "_cost": 0.50} for _ in range(30)]
        st = oj._band_stats(rows)
        assert st["n"] == 30
        assert st["win_rate"] == 1.0
        assert st["significant_95"] is True
        assert st["verdict"] == "significant"

    def test_not_significant_when_not_enough_rows(self):
        rows = [{"_win": True, "_cost": 0.70} for _ in range(29)]
        st = oj._band_stats(rows)
        assert st["n"] == 29
        assert st["verdict"] == "too_few_rows_n=29"

    def test_cost_includes_fee_optimistic_basis(self):
        rows = [{"_win": True, "_cost": 0.70}] * 30
        st = oj._band_stats(rows)
        assert abs(st["realized_roi_pct"] - 42.857) < 0.01

    def test_cost_ask_includes_0_01_fee(self):
        rows = [{"_win": True, "_cost": 0.70}] * 30
        st = oj._band_stats(rows)
        assert abs(st["realized_roi_pct_at_ask"] - 40.845) < 0.01


# ---------------------------------------------------------------------------
# _bootstrap_roi_ci tests
# ---------------------------------------------------------------------------

class TestBootstrapROICI:
    def test_less_than_2_rows(self):
        res = oj._bootstrap_roi_ci([{"_win": True, "_cost": 0.70}])
        assert res["n"] == 1
        assert "note" in res

    def test_empty_rows(self):
        res = oj._bootstrap_roi_ci([])
        assert res["n"] == 0
        assert "note" in res

    def test_returns_ci_fields(self):
        rows = [{"_win": True if i % 2 == 0 else False, "_cost": 0.70}
                for i in range(50)]
        res = oj._bootstrap_roi_ci(rows, resamples=100, seed=42)
        assert res["n"] == 50
        assert "roi_pct_median" in res
        assert "roi_pct_ci95_low" in res
        assert "roi_pct_ci95_high" in res
        assert "ci_excludes_zero" in res
        assert "ci_includes_zero" in res


# ---------------------------------------------------------------------------
# _multiple_testing tests
# ---------------------------------------------------------------------------

class TestMultipleTesting:
    def test_no_cell_meets_threshold(self):
        allowed = [{"_win": True, "_cost": 0.70}] * 10
        blocked = [{"_win": True, "_cost": 0.70}] * 10
        res = oj._multiple_testing(allowed, blocked)
        assert res["trials_m"] == 12
        assert "no cell reaches the n>=30 floor" in res["note"]

    def test_strongest_cell_selected(self):
        allowed = [{"_win": True, "_cost": 0.50}] * 40
        blocked = [{"_win": True, "_cost": 0.70}] * 40
        res = oj._multiple_testing(allowed, blocked)
        assert res["trials_m"] == 12
        assert res["strongest_cell"] == "admitted"
        assert res["n"] == 40
        assert "p_uncorrected" in res
        assert "alpha_bonferroni_per_test" in res
        assert "survives_bonferroni" in res


# ---------------------------------------------------------------------------
# join tests
# ---------------------------------------------------------------------------

class TestJoin:
    def test_missing_gate_log_returns_error(self, tmp_path, monkeypatch):
        missing = tmp_path / "nonexistent.jsonl"
        res = oj.join(gates_path=missing, cache_path=tmp_path / "cache.json")
        assert "gate_log" in res
        assert res["gate_log"]["error"] == "gate_log_missing"

    def test_empty_gates_returns_empty_funnel(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        gates.write_text("")
        cache = tmp_path / "cache.json"
        cache.write_text("{}")
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["gate_rows_total"] == 0
        assert res["funnel"]["rows_joined"] == 0

    def test_leaked_row_excluded(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        p = _gate_row(ts="2026-12-04T10:15:00Z", close_ts="2026-12-04T10:15:00Z")
        gates.write_text(json.dumps(p) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text("{}")
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["leaked_rows_excluded"] == 1
        assert res["funnel"]["rows_joined"] == 0

    def test_unsettled_row_excluded(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        p = _gate_row(ts="2026-12-04T10:00:00Z", close_ts="2026-12-04T10:15:00Z")
        gates.write_text(json.dumps(p) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text("{}")
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["unsettled_rows_excluded"] == 1
        assert res["funnel"]["rows_joined"] == 0

    def test_successful_join(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        p = _gate_row(ts="2026-12-04T10:00:00Z", close_ts="2026-12-04T10:15:00Z",
                      price_cents=70, fee=0.01)
        gates.write_text(json.dumps(p) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        mock_client = MagicMock()
        mock_client.get_market.return_value = {"result": "yes"}
        fake_kc = MagicMock()
        fake_kc.KalshiClient.return_value = mock_client
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["rows_joined"] == 1
        assert res["funnel"]["gate_rows_admitted"] == 1
        assert res["overall"]["admitted"]["n"] == 1
        assert res["overall"]["admitted"]["win_rate"] == 1.0

    def test_blocked_row_not_admitted(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        p = _gate_row(ts="2026-12-04T10:00:00Z", close_ts="2026-12-04T10:15:00Z",
                      decision="block")
        gates.write_text(json.dumps(p) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["gate_rows_blocked"] == 1
        assert res["funnel"]["gate_rows_admitted"] == 0
        # Blocked rows are still joined (row joined), just not in admitted list
        assert res["funnel"]["rows_joined"] == 1
        assert res["overall"]["blocked"]["n"] == 1
        assert res["overall"]["admitted"]["n"] == 0

    def test_walk_forward_embargo(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        rows = [
            _gate_row(ts="2026-12-04T10:00:00Z", close_ts="2026-12-04T10:05:00Z",
                      price_cents=70, decision="allow"),
            _gate_row(ts="2026-12-04T10:06:00Z", close_ts="2026-12-04T10:20:00Z",
                      price_cents=70, decision="allow"),
        ]
        gates.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["rows_joined"] == 2
        wf = res["walk_forward"]
        assert "embargo_windows" in wf
        assert "measured_median_window_hint" in wf
        assert wf["embargo_windows"] == 1

    def test_main_entry_point(self, monkeypatch, tmp_path):
        gates = tmp_path / "gates.jsonl"
        gates.write_text("")
        cache = tmp_path / "cache.json"
        cache.write_text("{}")
        monkeypatch.setattr(sys, "argv", ["oci_launch.py", "--gates", str(gates),
                                          "--cache", str(cache)])
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            rc = oj.main()
        assert rc == 0


# ---------------------------------------------------------------------------
# Gap-filling tests for uncovered edges
# ---------------------------------------------------------------------------

class TestLoadGateRowsPermissionAndOSError:
    """load_gate_rows must return distinguishable errors, never silent []."""

    def test_permission_denied(self, tmp_path, monkeypatch):
        p = tmp_path / "gates.jsonl"
        p.write_text('{"ticker": "KXBTC15M"}\n', encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError("denied")):
            rows, info = oj.load_gate_rows(p)
        assert rows == []
        assert info["error"] == "permission_denied"
        assert "detail" in info

    def test_os_error(self, tmp_path, monkeypatch):
        p = tmp_path / "gates.jsonl"
        p.write_text('{"ticker": "KXBTC15M"}\n', encoding="utf-8")
        with patch("builtins.open", side_effect=OSError("disk error")):
            rows, info = oj.load_gate_rows(p)
        assert rows == []
        assert info["error"] == "os_error"
        assert "disk error" in info["detail"]


class TestBandStatsZeroCost:
    """_band_stats with cost=0 must produce nan ROI for the recorded basis."""

    def test_cost_zero_roi_is_nan(self):
        rows = [{"_win": True, "_cost": 0.0} for _ in range(30)]
        st = oj._band_stats(rows)
        assert st["n"] == 30
        # recorded basis: cost=0 → division by zero → nan
        assert math.isnan(st["realized_roi_pct"])
        # ask basis adds 0.01 → cost_ask > 0 → finite
        assert not math.isnan(st["realized_roi_pct_at_ask"])


class TestJoinPermissionDenied:
    """join must surface permission_denied from load_gate_rows."""

    def test_permission_denied_gate_log(self, tmp_path, monkeypatch):
        missing = tmp_path / "nonexistent.jsonl"
        missing.write_text('{"ticker": "KXBTC15M"}\n', encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError("denied")):
            res = oj.join(gates_path=missing, cache_path=tmp_path / "cache.json")
        assert "gate_log" in res
        assert res["gate_log"]["error"] == "permission_denied"


class TestJoinRowEdgeCases:
    """join must skip rows that can't produce a valid settled outcome."""

    def test_row_without_ticker_skipped(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        gates.write_text(json.dumps({
            "side": "yes", "entry_price_cents": 70, "fee": 0.01,
            "decision": "allow", "ts": "2026-12-04T10:00:00Z",
            "close_time": "2026-12-04T10:15:00Z",
        }) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text("{}")
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["gate_rows_total"] == 1
        assert res["funnel"]["gate_rows_with_ticker"] == 0
        assert res["funnel"]["rows_joined"] == 0

    def test_row_invalid_price_unsettled(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        gates.write_text(json.dumps({
            "ticker": "KXBTC15M", "side": "yes",
            "entry_price_cents": "not_a_number", "fee": 0.01,
            "decision": "allow", "ts": "2026-12-04T10:00:00Z",
            "close_time": "2026-12-04T10:15:00Z",
        }) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        mock_client = MagicMock()
        mock_client.get_market.return_value = {"result": "yes"}
        fake_kc = MagicMock()
        fake_kc.KalshiClient.return_value = mock_client
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["unsettled_rows_excluded"] == 1
        assert res["funnel"]["rows_joined"] == 0

    def test_row_price_zero_unsettled(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        gates.write_text(json.dumps({
            "ticker": "KXBTC15M", "side": "yes",
            "entry_price_cents": 0, "fee": 0.01,
            "decision": "allow", "ts": "2026-12-04T10:00:00Z",
            "close_time": "2026-12-04T10:15:00Z",
        }) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        mock_client = MagicMock()
        mock_client.get_market.return_value = {"result": "yes"}
        fake_kc = MagicMock()
        fake_kc.KalshiClient.return_value = mock_client
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["unsettled_rows_excluded"] == 1
        assert res["funnel"]["rows_joined"] == 0

    def test_row_bad_side_unsettled(self, tmp_path, monkeypatch):
        gates = tmp_path / "gates.jsonl"
        gates.write_text(json.dumps({
            "ticker": "KXBTC15M", "side": "maybe",
            "entry_price_cents": 70, "fee": 0.01,
            "decision": "allow", "ts": "2026-12-04T10:00:00Z",
            "close_time": "2026-12-04T10:15:00Z",
        }) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        mock_client = MagicMock()
        mock_client.get_market.return_value = {"result": "yes"}
        fake_kc = MagicMock()
        fake_kc.KalshiClient.return_value = mock_client
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        assert res["funnel"]["unsettled_rows_excluded"] == 1
        assert res["funnel"]["rows_joined"] == 0


class TestBootstrapROICINonPositiveCost:
    """_bootstrap_roi_ci must report a note when every resample has non-positive cost."""

    def test_every_resample_non_positive_cost(self):
        # _cost negative enough that _cost + 0.01 <= 0 for every resample
        rows = [{"_win": True, "_cost": -0.02} for _ in range(10)]
        res = oj._bootstrap_roi_ci(rows, resamples=50, seed=1)
        assert res["n"] == 10
        assert "note" in res
        assert "non-positive cost" in res["note"]
        assert "roi_pct_median" not in res


class TestMultipleTestingSurvivesBonferroni:
    """_multiple_testing must report survives_bonferroni=True when a cell clears the corrected bar."""

    def test_survives_bonferroni_true(self):
        # 240 wins of 250 at 75c: edge large, z very high → survives Bonferroni
        blocked = [{"_win": i < 240, "_cost": 0.75} for i in range(250)]
        res = oj._multiple_testing([], blocked)
        assert res["trials_m"] == 12
        assert res["strongest_cell"] == "blocked"
        assert res["survives_bonferroni"] is True


class TestFetchResultsNonDictCache:
    """fetch_results on a non-dict cache: documents latent bug (TypeError on cache[t])."""

    def test_cache_is_list_raises_typeerror(self, tmp_path):
        cp = tmp_path / "cache.json"
        cp.write_text(json.dumps(["KXBTC15M", "KXETH15M"]))
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            with pytest.raises(TypeError):
                oj.fetch_results(["KXBTC15M"], cp)


class TestEmbargoParameterIsInert:
    """join(embargo_windows=N) records the argument but never applies an embargo.

    The module docstring (lines 26-27) requires any walk-forward split to
    EMBARGO at least one window length between train and test. The
    implementation only echoes the argument into walk_forward.embargo_windows;
    the funnel and the per-band ROI are identical for 0 and for 3. Pinning the
    current behaviour makes the gap visible and measurable instead of silently
    ignored.
    """

    def _joined(self, gates_path, cache_path, embargo):
        rows = [
            _gate_row(ts="2026-12-04T10:00:00Z", close_ts="2026-12-04T10:05:00Z",
                      price_cents=70, decision="allow"),
            _gate_row(ts="2026-12-04T10:06:00Z", close_ts="2026-12-04T10:20:00Z",
                      price_cents=70, decision="allow"),
            _gate_row(ts="2026-12-04T10:21:00Z", close_ts="2026-12-04T10:35:00Z",
                      price_cents=70, decision="allow"),
        ]
        gates_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        cache_path.write_text(json.dumps({"KXBTC15M": "yes"}))
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            return oj.join(gates_path=gates_path, cache_path=cache_path,
                          embargo_windows=embargo)

    def test_embargo_zero_and_three_produce_identical_results(self, tmp_path):
        zero = self._joined(tmp_path / "g0.jsonl", tmp_path / "c0.json", 0)
        three = self._joined(tmp_path / "g3.jsonl", tmp_path / "c3.json", 3)
        assert zero["funnel"] == three["funnel"]
        assert zero["overall"] == three["overall"]
        assert zero["realized_roi_admitted_by_band"] == \
            three["realized_roi_admitted_by_band"]
        # the parameter is echoed but does not gate anything
        assert three["walk_forward"]["embargo_windows"] == 3


class TestWindowHintIsMinimumNotMedian:
    """measured_median_window_hint is the MINIMUM positive window, not the median.

    The docstring calls it the measured median window length and uses it as the
    embargo hint; the implementation keeps the smallest positive span
    (horizon starts at 0 and is replaced by min(...) after the first row).
    Pinning the measured value makes the doc/impl mismatch visible.
    """

    def test_hint_is_the_minimum_window(self, tmp_path):
        gates = tmp_path / "gates.jsonl"
        rows = [
            _gate_row(ts="2026-12-04T10:00:00Z", close_ts="2026-12-04T10:10:00Z"),  # 600s
            _gate_row(ts="2026-12-04T10:20:00Z", close_ts="2026-12-04T10:25:00Z"),  # 300s
            _gate_row(ts="2026-12-04T10:40:00Z", close_ts="2026-12-04T11:00:00Z"),  # 1200s
        ]
        gates.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        cache = tmp_path / "cache.json"
        cache.write_text(json.dumps({"KXBTC15M": "yes"}))
        fake_kc = MagicMock()
        fake_kc.KalshiClient = MagicMock()
        with patch.dict(sys.modules, {"kalshi_client": fake_kc}):
            res = oj.join(gates_path=gates, cache_path=cache)
        # windows are 600s, 300s, 1200s: the hint is 300 (min), not 700 (median)
        assert res["walk_forward"]["measured_median_window_hint"] == 300.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
