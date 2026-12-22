"""Tests for binance_feed.py commodity spot fallback."""

import time
from types import SimpleNamespace

import binance_feed


def _make_mock_response(status_code, json_data):
    """Create a mock response object with json() and raise_for_status()."""
    resp = SimpleNamespace()
    resp.status_code = status_code
    resp._json = json_data

    def json_func():
        return resp._json

    def raise_for_status():
        if status_code >= 400:
            raise Exception(f"HTTP {status_code}")

    resp.json = json_func
    resp.raise_for_status = raise_for_status
    return resp


def _clear_commodity_cache():
    """Clear the commodity price cache between tests."""
    with binance_feed._commodity_cache_lock:
        binance_feed._commodity_cache.clear()


def test_pyth_price_decoding(monkeypatch):
    """Pyth price * 10**expo decoding with fail-closed None on stale/401."""
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if "SILVER" in url or "6afca47e1c79ecd0d2844327efb463478417a9d498dfb0915ce5e88ae6d952d3" in url:
            return _make_mock_response(200, {
                "parsed": [
                    {
                        "price": {
                            "price": "123450000",
                            "expo": -6,
                            "conf": "50000",
                            "publish_time": time.time(),
                        }
                    }
                ]
            })
        if "WTI" in url:
            return _make_mock_response(401, {"error": "unauthorized"})
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(binance_feed, "PYTH_API_KEY", "test_key_123")

    _clear_commodity_cache()

    # SILVER: valid price
    px = binance_feed._pyth_price("SILVER", timeout=10)
    assert px is not None
    assert abs(px - 123.45) < 0.001, f"Expected ~123.45, got {px}"

    # WTI: 401 -> fail-closed None
    px = binance_feed._pyth_price("WTI", timeout=10)
    assert px is None

    # Unknown symbol: None
    px = binance_feed._pyth_price("UNKNOWN", timeout=10)
    assert px is None


def test_pyth_price_stale_fail_closed(monkeypatch):
    """Stale publish_time -> fail-closed None."""
    import time

    now = time.time()
    stale_time = now - 100  # 100s ago, exceeds 30s TTL

    def fake_get(url, headers=None, timeout=None):
        if "SILVER" in url or "6afca47e1c79ecd0d2844327efb463478417a9d498dfb0915ce5e88ae6d952d3" in url:
            return _make_mock_response(200, {
                "parsed": [
                    {
                        "price": {
                            "price": "123450000",
                            "expo": -6,
                            "conf": "50000",
                            "publish_time": stale_time,
                        }
                    }
                ]
            })
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(binance_feed, "PYTH_API_KEY", "test_key_123")

    _clear_commodity_cache()

    px = binance_feed._pyth_price("SILVER", timeout=10)
    assert px is None, f"Expected None for stale price, got {px}"


def test_yahoo_price_decode(monkeypatch):
    """Yahoo Finance chart API price decoding."""
    def fake_get(url, headers=None, timeout=None):
        return _make_mock_response(200, {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 28.50,
                        }
                    }
                ]
            },
        })

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))

    _clear_commodity_cache()

    px = binance_feed._yahoo_price("SILVER", timeout=10)
    assert px == 28.50


def test_yahoo_price_fail_closed(monkeypatch):
    """Yahoo Finance error -> fail-closed None."""
    def fake_get(url, headers=None, timeout=None):
        raise Exception("network error")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))

    _clear_commodity_cache()

    px = binance_feed._yahoo_price("SILVER", timeout=10)
    assert px is None


def test_commodity_price_pyth_first(monkeypatch):
    """commodity_price tries Pyth first, then Yahoo fallback."""
    pyth_called = []
    yahoo_called = []

    def fake_get(url, headers=None, timeout=None):
        if "pyth" in url:
            pyth_called.append(url)
            return _make_mock_response(200, {
                "parsed": [
                    {
                        "price": {
                            "price": "123450000",
                            "expo": -6,
                            "conf": "50000",
                            "publish_time": time.time(),
                        }
                    }
                ]
            },
        )
        if "yahoo" in url:
            yahoo_called.append(url)
            return _make_mock_response(200, {
                "chart": {
                    "result": [
                        {
                            "meta": {
                                "regularMarketPrice": 28.75,
                            }
                        }
                    ]
                }
            },
        )
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(binance_feed, "PYTH_API_KEY", "test_key_123")

    _clear_commodity_cache()

    px = binance_feed._commodity_price("SILVER", timeout=10)
    assert px is not None
    assert abs(px - 123.45) < 0.001, f"Expected ~123.45, got {px}"
    assert len(pyth_called) == 1, f"Expected 1 Pyth call, got {len(pyth_called)}"
    assert len(yahoo_called) == 0, f"Expected 0 Yahoo calls, got {len(yahoo_called)}"
