#!/usr/bin/env python3
"""Gap 108-18: DRY-only third-pass edge audit of emit.py.

Existing suite (test_gap48_22_gap48_emit_helpers.py) covers:
  * Event routing via LANE_WEBHOOK_PATH mapping (delivery_class patched)
  * Mode determination: DRY_RUN=True -> mode="dry" passed to make_event
  * Error handling: n8n failure (execute_webhook raises) does not propagate
  * Invalid delivery_class raises KeyError (not caught)

This third-pass audit covers only the gaps those suites leave open:

* emit_event key parameter: deterministic event_id passed as key= to make_event
* emit_event severity parameter override: severity passed as severity= to make_event
* emit_event agent_id parameter override: agent_id passed as agent_id= to make_event
* emit_event mode override: mode="live" overrides DRY_RUN=True default
* emit_event mode live when DRY_RUN=False: defaults to "live"
* emit_event empty payload dict: {}
* emit_event empty source string: ""
* emit_event empty event_type string: ""
* SOURCES constant contents: ("kalshi_trader", "poly_us_trader")
* LANE_WEBHOOK_PATH completeness: all 3 lanes mapped correctly
* make_event positional args: source, mode, event_type, payload in order
* make_event keyword args: key=..., severity=..., agent_id=...

Pure/mocked fixtures, DRY only, no live network/keys/services.
"""
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import emit  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_n8n_client():
    mock = MagicMock()
    with patch("n8n_client.get_client", return_value=mock):
        yield mock


@pytest.fixture
def mock_config_dry_true(monkeypatch):
    monkeypatch.setattr(emit.config, "DRY_RUN", True)


@pytest.fixture
def mock_config_dry_false(monkeypatch):
    monkeypatch.setattr(emit.config, "DRY_RUN", False)


# ---------------------------------------------------------------------------
# emit_event: key parameter (gap)
# ---------------------------------------------------------------------------

class TestEmitEventKey:
    def test_emit_event_with_key_parameter(self, mock_n8n_client, mock_config_dry_true):
        """key is forwarded as key= to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"}, key="deterministic-key")
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["key"] == "deterministic-key"

    def test_emit_event_without_key_defaults_none(self, mock_n8n_client, mock_config_dry_true):
        """No key -> key=None passed to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["key"] is None


# ---------------------------------------------------------------------------
# emit_event: severity override (gap)
# ---------------------------------------------------------------------------

class TestEmitEventSeverity:
    def test_emit_event_with_severity_override(self, mock_n8n_client, mock_config_dry_true):
        """severity is forwarded as severity= to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="critical"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "risk_halt", {"msg": "halt"}, severity="critical")
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["severity"] == "critical"

    def test_emit_event_without_severity_defaults_none(self, mock_n8n_client, mock_config_dry_true):
        """No severity -> severity=None passed to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["severity"] is None


# ---------------------------------------------------------------------------
# emit_event: agent_id override (gap)
# ---------------------------------------------------------------------------

class TestEmitEventAgentId:
    def test_emit_event_with_agent_id_override(self, mock_n8n_client, mock_config_dry_true):
        """agent_id is forwarded as agent_id= to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"}, agent_id="custom-agent-1")
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["agent_id"] == "custom-agent-1"

    def test_emit_event_without_agent_id_defaults_none(self, mock_n8n_client, mock_config_dry_true):
        """No agent_id -> agent_id=None passed to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["agent_id"] is None


# ---------------------------------------------------------------------------
# emit_event: mode override (gap)
# ---------------------------------------------------------------------------

class TestEmitEventMode:
    def test_emit_event_mode_live_overrides_dry_run_true(self, mock_n8n_client, monkeypatch):
        """mode='live' overrides DRY_RUN=True default."""
        monkeypatch.setattr(emit.config, "DRY_RUN", True)
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"}, mode="live")
            # mode is positional arg index 1 (source, mode, event_type, payload)
            call_args = mock_make.call_args.args
            assert call_args[1] == "live"

    def test_emit_event_mode_live_when_dry_run_false(self, mock_n8n_client, mock_config_dry_false):
        """DRY_RUN=False -> mode defaults to 'live'."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
            call_args = mock_make.call_args.args
            assert call_args[1] == "live"

    def test_emit_event_mode_dry_when_dry_run_true(self, mock_n8n_client, mock_config_dry_true):
        """DRY_RUN=True -> mode defaults to 'dry' (no mode override)."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
            call_args = mock_make.call_args.args
            assert call_args[1] == "dry"


# ---------------------------------------------------------------------------
# emit_event: empty values (gap)
# ---------------------------------------------------------------------------

class TestEmitEventEmptyValues:
    def test_emit_event_empty_payload(self, mock_n8n_client, mock_config_dry_true):
        """Empty payload dict {} passed to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {})
            call_args = mock_make.call_args.args
            assert call_args[3] == {}

    def test_emit_event_empty_source(self, mock_n8n_client, mock_config_dry_true):
        """Empty source string '' passed to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("", "order_placed", {"id": "1"})
            call_args = mock_make.call_args.args
            assert call_args[0] == ""

    def test_emit_event_empty_event_type(self, mock_n8n_client, mock_config_dry_true):
        """Empty event_type string '' passed to make_event."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "", {"id": "1"})
            call_args = mock_make.call_args.args
            assert call_args[2] == ""


# ---------------------------------------------------------------------------
# SOURCES and LANE_WEBHOOK_PATH constants (gap)
# ---------------------------------------------------------------------------

class TestConstants:
    def test_sources_constant(self):
        """SOURCES contains both trader identities."""
        assert emit.SOURCES == ("kalshi_trader", "poly_us_trader")
        assert len(emit.SOURCES) == 2

    def test_lane_webhook_path_completeness(self):
        """LANE_WEBHOOK_PATH maps all 3 lanes correctly."""
        assert emit.LANE_WEBHOOK_PATH == {
            "critical": "superbot-critical-alert",
            "normal": "superbot-trade",
            "telemetry": "superbot-monitor",
        }
        assert len(emit.LANE_WEBHOOK_PATH) == 3


# ---------------------------------------------------------------------------
# emit_event: make_event positional/keyword args (gap)
# ---------------------------------------------------------------------------

class TestEmitEventMakeEventArgs:
    def test_make_event_positional_args_order(self, mock_n8n_client, mock_config_dry_true):
        """make_event called with (source, mode, event_type, payload) in order."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1", "price": 50.0})
            call_args = mock_make.call_args.args
            assert call_args[0] == "kalshi_trader"  # source
            assert call_args[1] == "dry"  # mode
            assert call_args[2] == "order_placed"  # event_type
            assert call_args[3] == {"id": "1", "price": 50.0}  # payload

    def test_make_event_keyword_args(self, mock_n8n_client, mock_config_dry_true):
        """make_event called with key=..., severity=..., agent_id=... keyword args."""
        with patch("emit.make_event") as mock_make, \
             patch("emit.delivery_class", return_value="normal"):
            mock_make.return_value = SimpleNamespace(to_dict=lambda: {})
            emit.emit_event("kalshi_trader", "order_placed", {"id": "1"},
                            key="det-key", severity="info", agent_id="agent-42")
            call_kwargs = mock_make.call_args.kwargs
            assert call_kwargs["key"] == "det-key"
            assert call_kwargs["severity"] == "info"
            assert call_kwargs["agent_id"] == "agent-42"

    def test_make_event_returned_emitted(self, mock_n8n_client, mock_config_dry_true):
        """The event returned by make_event is what get_event().to_dict() emits."""
        fake_event = SimpleNamespace(to_dict=lambda: {"event_id": "det-id", "type": "order_placed"})
        with patch("emit.make_event", return_value=fake_event), \
             patch("emit.delivery_class", return_value="normal"):
            result = emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
            # execute_webhook called with fake_event.to_dict()
            call_args = mock_n8n_client.execute_webhook.call_args
            assert call_args[0][1] == {"event_id": "det-id", "type": "order_placed"}
            # emit_event returns the event object
            assert result is fake_event


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
