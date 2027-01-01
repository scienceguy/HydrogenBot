"""Tests for scripts/enrich_spot.py (GAP59-06).

Verifies enrich_spot: core logic, boundaries, malformed/empty input,
pure/mocked fixtures.
Target scope: scripts/enrich_spot.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import enrich_spot as es


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_coinbase_df(ts_close_pairs):
    """Build a candles DataFrame like Coinbase returns: ts, low, high, open, close, volume."""
    rows = []
    for ts, close in ts_close_pairs:
        rows.append({"ts": ts, "low": close, "high": close, "open": close, "close": close, "volume": 1.0})
    return pd.DataFrame(rows)


def _make_hf_df(rows=None):
    if rows is None:
        rows = [
            {"ticker": "KXBTC15M", "coin": "BTC", "open_ts": 1764720000, "minute": 1},
            {"ticker": "KXETH15M", "coin": "ETH", "open_ts": 1764720000, "minute": 2},
        ]
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_coins(self):
        assert es.COINS == ("BTC", "ETH", "SOL", "XRP", "DOGE")

    def test_coinbase_product(self):
        assert es.COINBASE_PRODUCT["BTC"] == "BTC-USD"
        assert es.COINBASE_PRODUCT["ETH"] == "ETH-USD"
        assert es.COINBASE_PRODUCT["SOL"] == "SOL-USD"
        assert es.COINBASE_PRODUCT["XRP"] == "XRP-USD"
        assert es.COINBASE_PRODUCT["DOGE"] == "DOGE-USD"

    def test_kraken_pair(self):
        assert es.KRAKEN_PAIR["BTC"] == "XBTUSD"
        assert es.KRAKEN_PAIR["ETH"] == "ETHUSD"
        assert es.KRAKEN_PAIR["SOL"] == "SOLUSD"
        assert es.KRAKEN_PAIR["XRP"] == "XRPUSD"
        assert es.KRAKEN_PAIR["DOGE"] == "XDGUSD"

    def test_chunk_hours(self):
        assert es.CHUNK_HOURS == 5
        assert es.CHUNK_SECONDS == 5 * 3600


# ---------------------------------------------------------------------------
# _cache_path tests
# ---------------------------------------------------------------------------

class TestCachePath:
    def test_cache_path(self):
        p = es._cache_path("2026-09-29")
        assert str(p).endswith("quote_history_2026-09-29.parquet")


# ---------------------------------------------------------------------------
# load_hf_day tests
# ---------------------------------------------------------------------------

class TestLoadHfDay:
    def test_nonexistent_raises(self, monkeypatch, tmp_path):
        monkeypatch.setattr(es, "HF_CACHE", tmp_path / "hf_cache")
        with patch.object(es, "pd") as mock_pd:
            mock_pd.read_parquet.side_effect = FileNotFoundError("no file")
            with pytest.raises(FileNotFoundError):
                es.load_hf_day("2026-09-29")

    def test_downloads_when_missing(self, tmp_path, monkeypatch):
        cache_dir = tmp_path / "hf_cache"
        cache_dir.mkdir()
        local = cache_dir / "quote_history_2026-09-29.parquet"
        df = pd.DataFrame({"ticker": ["KXBTC15M"], "coin": ["BTC"], "open_ts": [1], "minute": [1]})
        df.to_parquet(local)

        monkeypatch.setattr(es, "HF_CACHE", cache_dir)
        result = es.load_hf_day("2026-09-29")
        assert len(result) == 1
        assert result.iloc[0]["coin"] == "BTC"


# ---------------------------------------------------------------------------
# fetch_coinbase_candles tests
# ---------------------------------------------------------------------------

class TestFetchCoinbaseCandles:
    def test_empty_when_no_data(self, monkeypatch):
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status.return_value = None
        monkeypatch.setattr(es.requests, "get", lambda *a, **k: mock_resp)
        result = es.fetch_coinbase_candles("BTC-USD", 1000, 2000)
        assert len(result) == 0

    def test_returns_dataframe(self, monkeypatch):
        df_in = _make_coinbase_df([(1000, 50000.0), (1060, 50100.0)])
        mock_resp = MagicMock()
        mock_resp.json.return_value = df_in.to_dict("records")
        mock_resp.raise_for_status.return_value = None
        monkeypatch.setattr(es.requests, "get", lambda *a, **k: mock_resp)
        result = es.fetch_coinbase_candles("BTC-USD", 1000, 2000)
        assert len(result) == 2
        assert "close" in result.columns


# ---------------------------------------------------------------------------
# fetch_kraken_price tests
# ---------------------------------------------------------------------------

class TestFetchKrakenPrice:
    def test_returns_price(self, monkeypatch):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"result": {"XXBTZUSD": {"c": ["50000.0", "1.0"]}}}
        mock_resp.raise_for_status.return_value = None
        monkeypatch.setattr(es.requests, "get", lambda *a, **k: mock_resp)
        price = es.fetch_kraken_price("BTC")
        assert price == 50000.0

    def test_returns_none_for_unknown_coin(self):
        assert es.fetch_kraken_price("ZZZ") is None

    def test_returns_none_on_error(self, monkeypatch):
        monkeypatch.setattr(es.requests, "get", lambda *a, **k: (_ for _ in ()).throw(Exception("net")))
        price = es.fetch_kraken_price("BTC")
        assert price is None


# ---------------------------------------------------------------------------
# _sigma tests
# ---------------------------------------------------------------------------

class TestSigma:
    def test_flat_series_zero(self):
        s = pd.Series([100.0, 100.0, 100.0, 100.0])
        result = es._sigma(s)
        assert (result == 0.0).all()

    def test_single_value(self):
        s = pd.Series([100.0])
        result = es._sigma(s)
        assert result.iloc[0] == 0.0

    def test_positive_vol(self):
        s = pd.Series([100.0, 101.0, 102.0, 103.0, 104.0])
        result = es._sigma(s)
        assert result.iloc[-1] > 0

    def test_handles_nonpositive(self):
        s = pd.Series([0.0, -1.0, 100.0])
        result = es._sigma(s)
        assert not result.isna().all()


# ---------------------------------------------------------------------------
# enrich_day tests
# ---------------------------------------------------------------------------

class TestEnrichDay:
    def test_enrich_adds_columns(self, monkeypatch, tmp_path):
        df = _make_hf_df()
        monkeypatch.setattr(es, "load_hf_day", lambda d: df)
        monkeypatch.setattr(es, "fetch_coinbase_candles", lambda *a, **k: pd.DataFrame())
        monkeypatch.setattr(es, "fetch_kraken_price", lambda c: 50000.0)
        result = es.enrich_day("2026-09-29")
        assert "spot" in result.columns
        assert "sigma_per_min" in result.columns
        assert "_row_ts" not in result.columns

    def test_result_has_rows(self, monkeypatch):
        df = _make_hf_df()
        monkeypatch.setattr(es, "load_hf_day", lambda d: df)
        monkeypatch.setattr(es, "fetch_coinbase_candles", lambda *a, **k: pd.DataFrame())
        monkeypatch.setattr(es, "fetch_kraken_price", lambda c: 50000.0)
        result = es.enrich_day("2026-09-29")
        assert len(result) == 2

    def test_skips_empty_coin(self, monkeypatch, capsys):
        df = pd.DataFrame({"ticker": [], "coin": [], "open_ts": [], "minute": []})
        monkeypatch.setattr(es, "load_hf_day", lambda d: df)
        fetch_calls = []
        def fake_fetch(*a, **k):
            fetch_calls.append(a)
            return pd.DataFrame()
        monkeypatch.setattr(es, "fetch_coinbase_candles", fake_fetch)
        monkeypatch.setattr(es, "fetch_kraken_price", lambda c: 50000.0)
        result = es.enrich_day("2026-09-29")
        assert len(result) == 0
        assert len(fetch_calls) == 0  # no coins, no fetches


# ---------------------------------------------------------------------------
# main tests
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_returns_zero(self, monkeypatch, tmp_path, capsys):
        out_dir = tmp_path / "enriched"
        monkeypatch.setattr(sys, "argv", ["enrich_spot.py", "--days", "2026-09-29",
                                          "--out-dir", str(out_dir)])
        enrich_df = pd.DataFrame({"coin": ["BTC"], "spot": [50000.0],
                                  "sigma_per_min": [0.1], "ticker": ["KXBTC15M"]})
        with patch.object(es, "enrich_day", return_value=enrich_df), \
             patch.object(es, "ENRICHED_DIR", out_dir), \
             patch.object(es, "COINS", ("BTC",)):
            rc = es.main()
        assert rc == 0
        captured = capsys.readouterr()
        assert "2026-09-29:" in captured.out

    def test_main_returns_one_on_error(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["derive_poly_creds.py", "--days", "2026-09-29"])
        with patch.object(es, "enrich_day", side_effect=Exception("boom")):
            rc = es.main()
        assert rc == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
