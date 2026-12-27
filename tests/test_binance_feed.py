"""Tests for binance_feed.py commodity spot fallback."""

from types import SimpleNamespace

import binance_feed
import logging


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


def test_commodity_price_yahoo_only(monkeypatch):
    """commodity_price tries Yahoo Finance (Pyth absent)."""
    yahoo_called = []

    def fake_get(url, headers=None, timeout=None):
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

    _clear_commodity_cache()

    px = binance_feed._commodity_price("SILVER", timeout=10)
    assert px is not None
    assert abs(px - 28.75) < 0.001, f"Expected ~28.75, got {px}"
    assert len(yahoo_called) == 1, f"Expected 1 Yahoo call, got {len(yahoo_called)}"


def test_composite_price_warning_includes_symbol(monkeypatch, caplog):
    """All sources fail -> warning includes the symbol name."""
    def fake_get(url, params=None, timeout=None, headers=None, **kw):
        raise Exception("network error")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))

    with caplog.at_level(logging.WARNING, logger="binance_feed"):
        px = binance_feed.composite_price("HYPE", timeout=5)
    assert px is None
    assert any("HYPE" in r.getMessage() for r in caplog.records)
