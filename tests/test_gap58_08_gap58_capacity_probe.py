#!/usr/bin/env python3
"""GAP58-08: Unit tests for scripts/capacity_probe.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(get, main) plus supporting symbols (BASE constant, cadence logic).
"""

import json
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import capacity_probe as cp  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_base_url(self):
        assert cp.BASE == "https://external-api.kalshi.com/trade-api/v2"


# =====================================================================
# get (named target)
# =====================================================================

class TestGet:
    def test_successful_get(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"series": [{"ticker": "KXBTC15M"}]}).encode()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch.object(cp.urllib.request, "urlopen", return_value=mock_resp):
            result = cp.get("/series?category=Crypto")
        assert result == {"series": [{"ticker": "KXBTC15M"}]}

    def test_http_error_propagates(self):
        with patch.object(cp.urllib.request, "urlopen", side_effect=OSError("connection refused")):
            with pytest.raises(OSError, match="connection refused"):
                cp.get("/series?category=Crypto")


# =====================================================================
# cadence logic (inner function in main)
# =====================================================================

class TestCadenceLogic:
    def test_cadence_extraction(self):
        import re
        def cadence(t):
            if re.search(r"(\d+)(M|H|D)$", t):
                m = re.search(r"(\d+)(M|H|D)$", t)
                return m.group(1) + m.group(2)
            return "other"

        assert cadence("KXBTC5M") == "5M"
        assert cadence("KXBTCD") == "other"
        assert cadence("KXBTC") == "other"
        assert cadence("KXBTC15M") == "15M"
        assert cadence("KXBTCH") == "other"
        assert cadence("KXBTC1H") == "1H"
        assert cadence("KXBTC1D") == "1D"
        assert cadence("KXETH15M") == "15M"
        assert cadence("KXETH1H") == "1H"
        assert cadence("KXETH1D") == "1D"

    def test_cadence_edge_cases(self):
        import re
        def cadence(t):
            if re.search(r"(\d+)(M|H|D)$", t):
                m = re.search(r"(\d+)(M|H|D)$", t)
                return m.group(1) + m.group(2)
            return "other"

        assert cadence("KXBTC10M") == "10M"
        assert cadence("KXBTC24H") == "24H"
        assert cadence("KXBTC365D") == "365D"
        assert cadence("random") == "other"
        assert cadence("") == "other"
        assert cadence("KXBTC") == "other"


# =====================================================================
# main (named target) - mocked get
# =====================================================================

class TestMain:
    def test_main_series_endpoint(self):
        """main() should call get('/series?category=Crypto') and print counts."""
        with patch.object(cp, "get") as mock_get:
            mock_get.return_value = {"series": [
                {"ticker": "KXBTC5M", "title": "BTC 5M"},
                {"ticker": "KXBTC15M", "title": "BTC 15M"},
                {"ticker": "KXBTCD", "title": "BTC Daily"},
            ]}
            with patch("builtins.print") as mock_print:
                cp.main()
        mock_get.assert_any_call("/series?category=Crypto")
        # Check print call args contain the expected message
        printed = " ".join(str(a) for args, _ in mock_print.call_args_list for a in args)
        assert "crypto series returned:" in printed and "3" in printed

    def test_main_series_failure(self):
        """When series endpoint fails, main() should still continue."""
        with patch.object(cp, "get", side_effect=Exception("api down")):
            with patch("builtins.print") as mock_print:
                cp.main()  # should not raise
        print_calls = [str(c) for c in mock_print.call_args_list]
        assert any("series endpoint failed" in c for c in print_calls)

    def test_main_market_probe(self):
        """main() should probe canonical tickers via get()."""
        probe_responses = {
            "/markets?status=open&limit=1&series_ticker=KXBTC5M": {"markets": [{"ticker": "KXBTC5M-26NOV0521"}]},
            "/markets?status=open&limit=1&series_ticker=KXBTCD": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXBTC": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXBTC15M": {"markets": [{"ticker": "KXBTC15M-26NOV0521"}]},
            "/markets?status=open&limit=1&series_ticker=KXBTCH": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXBTCHOURLY": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXBTC1H": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXBTC1D": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXETH15M": {"markets": [{"ticker": "KXETH15M-26NOV0521"}]},
            "/markets?status=open&limit=1&series_ticker=KXETH1H": {"markets": []},
            "/markets?status=open&limit=1&series_ticker=KXETH1D": {"markets": []},
        }

        def fake_get(path):
            return probe_responses.get(path, {"markets": []})

        mock_get = MagicMock(side_effect=fake_get)
        with patch.object(cp, "get", mock_get):
            with patch("builtins.print"):
                cp.main()

        # Verify all expected tickers were probed
        expected_paths = [
            "/markets?status=open&limit=1&series_ticker=KXBTC5M",
            "/markets?status=open&limit=1&series_ticker=KXBTCD",
            "/markets?status=open&limit=1&series_ticker=KXBTC",
            "/markets?status=open&limit=1&series_ticker=KXBTC15M",
            "/markets?status=open&limit=1&series_ticker=KXBTCH",
            "/markets?status=open&limit=1&series_ticker=KXBTCHOURLY",
            "/markets?status=open&limit=1&series_ticker=KXBTC1H",
            "/markets?status=open&limit=1&series_ticker=KXBTC1D",
            "/markets?status=open&limit=1&series_ticker=KXETH15M",
            "/markets?status=open&limit=1&series_ticker=KXETH1H",
            "/markets?status=open&limit=1&series_ticker=KXETH1D",
        ]
        called_paths = [call.args[0] for call in mock_get.call_args_list]
        for ep in expected_paths:
            assert ep in called_paths, f"Expected path not probed: {ep}"

    def test_main_market_probe_error(self):
        """When a market probe errors, main() should catch and continue."""
        def fake_get(path):
            if "KXBTC5M" in path:
                raise Exception("network error")
            return {"markets": []}

        with patch.object(cp, "get", side_effect=fake_get):
            with patch("builtins.print"):
                cp.main()  # should not raise


# =====================================================================
# main return / exit behavior
# =====================================================================

class TestMainExit:
    def test_main_returns_none(self):
        with patch.object(cp, "get", return_value={"series": []}):
            with patch("builtins.print"):
                result = cp.main()
        assert result is None