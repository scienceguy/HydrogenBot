#!/usr/bin/env python3
"""GAP113-27: emit.py deep edge audit (DRY, test-only, pure/mocked).

Existing coverage: tests/test_gap108_18_gap108_emit_third_pass.py (17 tests)
pins key/severity/agent_id forwarding, mode overrides, empty source/event_type/
payload, the SOURCES and LANE_WEBHOOK_PATH constants, and the make_event
positional/keyword args. (Its docstring also references test_gap48_22, which is
not present in the tree; 108-18 is the only emit suite that exists.)

This file pins ONLY edges 108-18 leaves open:
  * execute_webhook receives the lane path for each delivery_class and
    fire_and_forget=True (108-18 asserts the payload but never the path/kwarg)
  * the `from n8n_client import get_client` sits INSIDE the try, so an
    ImportError/ModuleNotFoundError from that import is swallowed and the
    already-built event is still returned
  * make_event raising is OUTSIDE the try and propagates (not swallowed)
  * LANE_WEBHOOK_PATH[delivery_class(...)] is OUTSIDE the try, so an unknown
    delivery class raises KeyError and the webhook is never called
  * mode="" is falsy, so it falls back to the DRY_RUN default; but key="",
    severity="" and agent_id="" are forwarded verbatim (only mode uses `or`)
  * execute_webhook raising still returns the built event, after a warning log

Pure/mocked fixtures: no network, no keys, no live services, no production
edits. DRY_RUN untouched by the tests themselves (monkeypatched per test).
"""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import emit  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_n8n_client():
    mock = MagicMock()
    with patch("n8n_client.get_client", return_value=mock):
        yield mock


def _fake_event(event_id="e1"):
    return SimpleNamespace(to_dict=lambda: {"event_id": event_id, "type": "t"})


def _emit_with(monkeypatch, delivery, fake=None, mode=None, **kwargs):
    """Run emit_event with make_event/delivery_class patched; return (result, fake)."""
    monkeypatch.setattr(emit.config, "DRY_RUN", True)
    fake = fake if fake is not None else _fake_event()
    call_kwargs = {"key": None, "severity": None, "agent_id": None}
    call_kwargs.update(kwargs)
    with patch("emit.make_event", return_value=fake) as mock_make, \
            patch("emit.delivery_class", return_value=delivery):
        if mode is None:
            result = emit.emit_event("kalshi_trader", "order_placed", {"id": "1"},
                                     **call_kwargs)
        else:
            result = emit.emit_event("kalshi_trader", "order_placed", {"id": "1"},
                                     mode=mode, **call_kwargs)
    return result, fake, mock_make


# ---------------------------------------------------------------------------
# Webhook routing per delivery class + fire_and_forget (open in 108-18)
# ---------------------------------------------------------------------------

class TestWebhookRoutingPerDeliveryClass:
    def test_critical_path_used(self, mock_n8n_client, monkeypatch):
        result, fake, _ = _emit_with(monkeypatch, "critical")
        mock_n8n_client.execute_webhook.assert_called_once_with(
            "superbot-critical-alert", {"event_id": "e1", "type": "t"},
            fire_and_forget=True)
        assert result is fake

    def test_normal_path_used(self, mock_n8n_client, monkeypatch):
        _emit_with(monkeypatch, "normal")
        mock_n8n_client.execute_webhook.assert_called_once_with(
            "superbot-trade", {"event_id": "e1", "type": "t"},
            fire_and_forget=True)

    def test_telemetry_path_used(self, mock_n8n_client, monkeypatch):
        _emit_with(monkeypatch, "telemetry")
        mock_n8n_client.execute_webhook.assert_called_once_with(
            "superbot-monitor", {"event_id": "e1", "type": "t"},
            fire_and_forget=True)

    def test_fire_and_forget_true_passed(self, mock_n8n_client, monkeypatch):
        _emit_with(monkeypatch, "normal")
        _kwargs = mock_n8n_client.execute_webhook.call_args.kwargs
        assert _kwargs["fire_and_forget"] is True


# ---------------------------------------------------------------------------
# n8n import inside the try: import failure swallowed, event still returned
# ---------------------------------------------------------------------------

class TestN8nImportFailureSwallowed:
    def test_n8n_import_error_swallowed_and_event_returned(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        fake = _fake_event("import-fail")
        monkeypatch.setattr(emit.config, "DRY_RUN", True)
        # A None entry in sys.modules makes `from n8n_client import get_client`
        # raise ImportError; the import is inside the try, so it is swallowed.
        with patch.dict(sys.modules, {"n8n_client": None}), \
                patch("emit.make_event", return_value=fake), \
                patch("emit.delivery_class", return_value="normal"):
            result = emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
        assert result is fake
        assert "failed" in caplog.text


# ---------------------------------------------------------------------------
# Outside the try: make_event / delivery_class failures propagate
# ---------------------------------------------------------------------------

class TestOutsideTryFailuresPropagate:
    def test_make_event_failure_propagates(self, mock_n8n_client, monkeypatch):
        monkeypatch.setattr(emit.config, "DRY_RUN", True)
        with patch("emit.make_event",
                   side_effect=RuntimeError("boom")), \
                patch("emit.delivery_class", return_value="normal"):
            with pytest.raises(RuntimeError, match="boom"):
                emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
        mock_n8n_client.execute_webhook.assert_not_called()

    def test_unknown_delivery_class_key_error_propagates(self, mock_n8n_client,
                                                        monkeypatch):
        monkeypatch.setattr(emit.config, "DRY_RUN", True)
        with patch("emit.make_event", return_value=_fake_event()), \
                patch("emit.delivery_class", return_value="bogus"):
            with pytest.raises(KeyError):
                emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
        mock_n8n_client.execute_webhook.assert_not_called()


# ---------------------------------------------------------------------------
# Falsy mode falls back; empty keyword overrides are forwarded verbatim
# ---------------------------------------------------------------------------

class TestFalsyModeAndEmptyOverrides:
    def test_empty_mode_falls_back_to_dry(self, mock_n8n_client, monkeypatch):
        _result, _fake, mock_make = _emit_with(monkeypatch, "normal", mode="")
        assert mock_make.call_args.args[1] == "dry"

    def test_empty_key_forwarded_verbatim(self, mock_n8n_client, monkeypatch):
        _result, _fake, mock_make = _emit_with(monkeypatch, "normal", key="")
        assert mock_make.call_args.kwargs["key"] == ""

    def test_empty_severity_forwarded_verbatim(self, mock_n8n_client, monkeypatch):
        _result, _fake, mock_make = _emit_with(monkeypatch, "normal", severity="")
        assert mock_make.call_args.kwargs["severity"] == ""

    def test_empty_agent_id_forwarded_verbatim(self, mock_n8n_client, monkeypatch):
        _result, _fake, mock_make = _emit_with(monkeypatch, "normal", agent_id="")
        assert mock_make.call_args.kwargs["agent_id"] == ""


# ---------------------------------------------------------------------------
# Webhook failure still returns the built event, after a warning
# ---------------------------------------------------------------------------

class TestWebhookFailureStillReturnsEvent:
    def test_webhook_failure_returns_event_and_logs(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        fake = _fake_event("webhook-fail")
        monkeypatch.setattr(emit.config, "DRY_RUN", True)
        with patch("emit.make_event", return_value=fake), \
                patch("emit.delivery_class", return_value="normal"), \
                patch("n8n_client.get_client") as get_client:
            get_client.return_value.execute_webhook.side_effect = \
                RuntimeError("n8n down")
            result = emit.emit_event("kalshi_trader", "order_placed", {"id": "1"})
        assert result is fake
        assert "failed" in caplog.text
        assert "n8n down" in caplog.text


if __name__ == "__main__":
    pytest.main([__file__, "-v"])