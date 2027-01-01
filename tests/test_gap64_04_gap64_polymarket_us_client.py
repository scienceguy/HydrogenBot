#!/usr/bin/env python3
"""Extended audit tests for polymarket_us_client.py (GAP64-04).

Focuses on public symbols not yet referenced by existing tests:
- get_order_by_id()
- get_active_liquidity_programs()

Plus edge cases for credential loading, URL quoting, and malformed inputs.
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import polymarket_us_client  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def no_env(monkeypatch):
    """Clear env vars so credential lookups fall back to BW mirror / defaults."""
    monkeypatch.delenv("POLYMARKET_KEY_ID", raising=False)
    monkeypatch.delenv("POLYMARKET_SECRET_KEY", raising=False)
    monkeypatch.setenv("BW_DIR", str(Path(tempfile.mkdtemp()) / "nonexistent"))


@pytest.fixture
def valid_env(monkeypatch):
    """Set valid env credentials."""
    monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
    monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")


# ---------------------------------------------------------------------------
# get_order_by_id
# ---------------------------------------------------------------------------


class TestGetOrderById:
    def test_get_order_by_id_returns_dict(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {
            "id": "ORD-123",
            "clientOrderId": "client-1",
            "state": "ORDER_STATE_NEW",
        }
        monkeypatch.setattr(polymarket_us_client, "_get_authenticated_client", lambda: mock_client)

        result = polymarket_us_client.get_order_by_id("ORD-123")

        assert result == {"id": "ORD-123", "clientOrderId": "client-1", "state": "ORDER_STATE_NEW"}
        mock_client.get.assert_called_once_with("/v1/order/ORD-123", authenticated=True)

    def test_get_order_by_id_quotes_slug(self, monkeypatch):
        """Special characters in order ID must be URL-quoted."""
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"id": "ORD-123"}
        monkeypatch.setattr(polymarket_us_client, "_get_authenticated_client", lambda: mock_client)

        polymarket_us_client.get_order_by_id("ORD-123 space!@#")
        mock_client.get.assert_called_once_with(
            "/v1/order/ORD-123%20space%21%40%23", authenticated=True
        )

    def test_get_order_by_id_empty_id(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"id": ""}
        monkeypatch.setattr(polymarket_us_client, "_get_authenticated_client", lambda: mock_client)

        result = polymarket_us_client.get_order_by_id("")
        assert result == {"id": ""}
        mock_client.get.assert_called_once_with("/v1/order/", authenticated=True)

    def test_get_order_by_id_raises_on_client_error(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.side_effect = RuntimeError("boom")
        monkeypatch.setattr(polymarket_us_client, "_get_authenticated_client", lambda: mock_client)

        with pytest.raises(polymarket_us_client.PolymarketAPIError):
            polymarket_us_client.get_order_by_id("ORD-123")

    def test_get_order_by_id_uses_orders_rate_limit_lane(self, monkeypatch):
        """Confirms get_order_by_id uses the orders lane, not reads lane."""
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"id": "ORD-123"}
        monkeypatch.setattr(polymarket_us_client, "_get_authenticated_client", lambda: mock_client)

        captured = {}
        original = polymarket_us_client._enforce_rate_limit

        def fake_enforce(lane="reads"):
            captured["lane"] = lane
            return original(lane=lane)

        monkeypatch.setattr(polymarket_us_client, "_enforce_rate_limit", fake_enforce)
        polymarket_us_client.get_order_by_id("ORD-123")
        assert captured["lane"] == "orders"

    def test_get_order_by_id_no_client_raises(self, monkeypatch):
        monkeypatch.setattr(polymarket_us_client, "_get_authenticated_client", lambda: None)
        with pytest.raises(polymarket_us_client.PolymarketAPIError):
            polymarket_us_client.get_order_by_id("ORD-123")


# ---------------------------------------------------------------------------
# get_active_liquidity_programs
# ---------------------------------------------------------------------------


class TestGetActiveLiquidityPrograms:
    def test_get_active_liquidity_programs_returns_dict(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {
            "programs": [
                {
                    "marketSlug": "cpc-btc-updown-15m-2026-12-05-0030z",
                    "programId": "prog-1",
                    "timePeriods": [
                        {
                            "programType": "liquidityProgram",
                            "rewardPool": "1000.0",
                            "discountFactor": "0.05",
                            "targetSize": "50000.0",
                            "maxSpread": "0.02",
                            "status": "ACTIVE",
                            "category": "crypto",
                            "subcategory": "15M",
                        }
                    ],
                }
            ]
        }
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        result = polymarket_us_client.get_active_liquidity_programs()

        assert isinstance(result, dict)
        assert "programs" in result
        assert len(result["programs"]) == 1
        assert result["programs"][0]["marketSlug"] == "cpc-btc-updown-15m-2026-12-05-0030z"
        assert result["never_credited"] is True
        assert "error" not in result

    def test_get_active_liquidity_programs_no_client(self, monkeypatch):
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: None)
        result = polymarket_us_client.get_active_liquidity_programs()
        assert result == {"error": "no_authenticated_client", "never_credited": True}

    def test_get_active_liquidity_programs_empty_list(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {}
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        result = polymarket_us_client.get_active_liquidity_programs()
        assert result == {"programs": [], "never_credited": True}

    def test_get_active_liquidity_programs_handles_none_programs(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"programs": None}
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        result = polymarket_us_client.get_active_liquidity_programs()
        assert result == {"programs": [], "never_credited": True}

    def test_get_active_liquidity_programs_uses_reads_lane(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"programs": []}
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        captured = {}
        original = polymarket_us_client._enforce_rate_limit

        def fake_enforce(lane="reads"):
            captured["lane"] = lane
            return original(lane=lane)

        monkeypatch.setattr(polymarket_us_client, "_enforce_rate_limit", fake_enforce)
        polymarket_us_client.get_active_liquidity_programs()
        assert captured["lane"] == "reads"

    def test_get_active_liquidity_programs_handles_exception(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.side_effect = RuntimeError("boom")
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        result = polymarket_us_client.get_active_liquidity_programs()
        assert result["never_credited"] is True
        assert "error" in result
        assert "RuntimeError" in result["error"]

    def test_get_active_liquidity_programs_uses_reads_lane_never_orders(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"programs": []}
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        captured = {}
        original = polymarket_us_client._enforce_rate_limit

        def fake_enforce(lane="reads"):
            captured["lane"] = lane
            return original(lane=lane)

        monkeypatch.setattr(polymarket_us_client, "_enforce_rate_limit", fake_enforce)
        polymarket_us_client.get_active_liquidity_programs()
        assert captured["lane"] == "reads"
        assert captured["lane"] != "orders"

    def test_get_active_liquidity_programs_with_no_rate_limit_env(self, monkeypatch):
        # Clear env so default rate limit applies
        monkeypatch.delenv("POLYMARKET_MIN_GAP_SECONDS", raising=False)
        monkeypatch.setenv("POLYMARKET_KEY_ID", "test-key-id-36-char-long-xyz1234")
        monkeypatch.setenv("POLYMARKET_SECRET_KEY", "test-secret-key-88-char-base64-xyz1234567890ab")
        mock_client = MagicMock()
        mock_client.get.return_value = {"programs": []}
        monkeypatch.setattr(polymarket_us_client, "_get_client", lambda: mock_client)

        result = polymarket_us_client.get_active_liquidity_programs()
        assert result == {"programs": [], "never_credited": True}