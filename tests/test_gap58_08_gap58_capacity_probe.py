#!/usr/bin/env python3
"""GAP58-08: Unit tests for scripts/capacity_probe.py.

Tests cover:
  * get: GET request to BASE + path, returns parsed JSON, includes User-Agent
  * cadence: extracts cadence suffix (digits + M/H/D) from ticker, returns "other"
  * Module constants: BASE
  * main: CLI entry point (mocked get)
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import capacity_probe as cp  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_base(self):
        """BASE is the Kalshi trade API URL."""
        assert cp.BASE == "https://external-api.kalshi.com/trade-api/v2"


# --- Test class: get ------------------------------------------------------

class TestGet:
    """get: GET request to BASE + path, returns parsed JSON."""

    def test_get_returns_json(self, monkeypatch):
        """Successful GET returns parsed JSON dict."""
        fake_resp = MagicMock()
        fake_resp.read.return_value = b'{"series": [{"ticker": "KXBTC15M"}]}'
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        def fake_urlopen(req, timeout=30):
            assert req.method == "GET"
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        result = cp.get("/series?category=Crypto")
        assert result == {"series": [{"ticker": "KXBTC15M"}]}

    def test_get_includes_user_agent(self, monkeypatch):
        """Request includes superbot-capacity User-Agent header."""
        fake_resp = MagicMock()
        fake_resp.read.return_value = b"{}"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["headers"] = dict(req.header_items())
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        cp.get("/series?category=Crypto")
        assert captured["headers"]["User-Agent"] == "superbot-capacity/1.0"

    def test_get_constructs_full_url(self, monkeypatch):
        """GET URL combines BASE with path."""
        fake_resp = MagicMock()
        fake_resp.read.return_value = b"{}"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        cp.get("/series?category=Crypto")
        assert captured["url"] == "https://external-api.kalshi.com/trade-api/v2/series?category=Crypto"

    def test_get_exception_propagates(self, monkeypatch):
        """Network exception propagates to caller."""
        def fake_urlopen(req, timeout=None):
            raise Exception("network error")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        try:
            cp.get("/series?category=Crypto")
        except Exception as e:
            assert "network error" in str(e)
        else:
            pytest.fail("expected exception to propagate")


# --- Test class: cadence --------------------------------------------------

class TestCadence:
    """cadence: extracts cadence suffix from ticker."""

    def test_cadence_5m(self):
        """5M suffix extracted."""
        assert cp.cadence("KXBTC5M") == "5M"

    def test_cadence_15m(self):
        """15M suffix extracted."""
        assert cp.cadence("KXBTC15M") == "15M"

    def test_cadence_1h(self):
        """1H suffix extracted."""
        assert cp.cadence("KXBTCH") == "1H"

    def test_cadence_1d(self):
        """1D suffix extracted."""
        assert cp.cadence("KXBTC1D") == "1D"

    def test_cadence_multi_digit(self):
        """Multi-digit cadence extracted."""
        assert cp.cadence("KXETH120M") == "120M"

    def test_cadence_no_match(self):
        """No cadence suffix returns 'other'."""
        assert cp.cadence("KXBTC") == "other"
        assert cp.cadence("KXBTCHOURLY") == "other"
        assert cp.cadence("random") == "other"
        assert cp.cadence("") == "other"

    def test_cadence_h_suffix(self):
        """H suffix extracted."""
        assert cp.cadence("KXETH1H") == "1H"


# --- Test class: main (mocked) --------------------------------------------

class TestMain:
    """main: CLI entry point (mocked get)."""

    def test_main_runs(self, monkeypatch, capsys):
        """main runs and prints output without network."""
        def fake_get(path):
            return {"series": []}

        monkeypatch.setattr(cp, "get", fake_get)

        try:
            cp.main()
        except SystemExit:
            pass

        out = capsys.readouterr().out
        assert "crypto series returned:" in out
        assert "=== open-market probe" in out

    def test_main_with_series(self, monkeypatch, capsys):
        """main reports series count and buckets."""
        def fake_get(path):
            if path == "/series?category=Crypto":
                return {"series": [
                    {"ticker": "KXBTC5M", "title": "BTC 5M"},
                    {"ticker": "KXBTC15M", "title": "BTC 15M"},
                ]}
            return {"markets": []}

        monkeypatch.setattr(cp, "get", fake_get)

        try:
            cp.main()
        except SystemExit:
            pass

        out = capsys.readouterr().out
        assert "crypto series returned: 2" in out
        assert "=== cadence 5M: 1 series ===" in out
        assert "=== cadence 15M: 1 series ===" in out
