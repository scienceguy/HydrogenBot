"""
emit.py — N3: typed event emission for both traders through the N2 client.

One envelope (events.make_event), one emission path (n8n_client outbox).
Delivery is durable: critical/normal events persist to local_db.event_outbox
and are retried with backoff by the sender threads; telemetry coalesces.

Webhook routing (lane -> path, matching n8n/workflows/ JSONs):
    critical  -> superbot-critical-alert  (HMAC-verified, routes the page)
    normal    -> superbot-trade           (order/fill/settlement processing)
    telemetry -> superbot-monitor         (ack-only sink)
"""

import logging
from typing import Optional

import config
from events import delivery_class, make_event

log = logging.getLogger(__name__)

LANE_WEBHOOK_PATH = {
    "critical": "superbot-critical-alert",
    "normal": "superbot-trade",
    "telemetry": "superbot-monitor",
}

SOURCES = ("kalshi_trader", "poly_us_trader")

def emit_event(source: str, event_type: str, payload: dict, *,
               key: Optional[str] = None,
               severity: Optional[str] = None,
               mode: Optional[str] = None,
               agent_id: Optional[str] = None) -> object:
    """Build the N3 envelope and hand it to the durable outbox.

    `key` makes the event_id deterministic so a replayed settlement/fill
    dedupes downstream. Never raises: an event is telemetry-grade — the
    trading cycle must not fail because n8n is down (D1).
    """
    ev = make_event(source, mode or ("dry" if config.DRY_RUN else "live"),
                    event_type, payload, key=key, severity=severity,
                    agent_id=agent_id)
    path = LANE_WEBHOOK_PATH[delivery_class(event_type)]
    try:
        from n8n_client import get_client
        get_client().execute_webhook(path, ev.to_dict(), fire_and_forget=True)
    except Exception as e:
        log.warning("emit_event(%s) failed (event still durable?): %s", event_type, e)
    return ev
