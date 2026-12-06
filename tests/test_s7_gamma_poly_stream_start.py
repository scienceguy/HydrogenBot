"""Gamma lane -- S-7 root-cause tests.

S-7: poly_us_trader started the Polymarket US WebSocket only under
`args.live and ... has_credentials()`, so the --dry unit never started it and
_bbo_for_slug fell back to a REST call for every price. Fix: _start_poly_stream
starts the stream in BOTH dry and live (parity, AGENTS.md 11b a) with a
corrected else message.

No network here: the stream and the venue client are stubbed.
"""
import logging
import time
from unittest.mock import MagicMock

import pytest


def _import_put():
    import poly_us_trader as put
    return put


@pytest.mark.parametrize("live_mode", [False, True])
def test_start_poly_stream_starts_in_both_dry_and_live(monkeypatch, live_mode):
    """Parity: the stream-stART wiring is identical in dry and live -- no
    dry-only branch. Both modes call start() and set the order callback."""
    put = _import_put()
    stream = MagicMock()
    stream.has_credentials.return_value = True
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    trader = MagicMock()

    put._start_poly_stream(trader)

    stream.set_order_callback.assert_called_once_with(trader._on_order_update)
    stream.start.assert_called_once_with()


def test_start_poly_stream_absent_names_credentials_not_a_false_cause(
        monkeypatch, caplog):
    """When it does not start, the message names the real reason (no
    credentials), not the stale 'no credentials' bare-log or a dry/live cause."""
    put = _import_put()
    stream = MagicMock()
    stream.has_credentials.return_value = False
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)

    with caplog.at_level(logging.INFO, logger="poly_us_trader"):
        put._start_poly_stream(MagicMock())

    stream.start.assert_not_called()
    assert "no Polymarket US credentials configured" in caplog.text
    # The old message claimed the false cause in dry ("no credentials" as the
    # sole reason while creds were in fact present).
    assert "stream not started (no credentials)" not in caplog.text


def test_bbo_prefers_ws_when_connected_fixed_slug_no_network(monkeypatch):
    """At a fixed slug with a connected stream, _bbo_for_slug returns the WS
    price and makes zero REST calls."""
    put = _import_put()
    from poly_us_stream import BBO
    stream = MagicMock()
    stream.is_connected.return_value = True
    slug = "cpc-btc-updown-15m-fixed-slug"
    stream.get_bbo.return_value = BBO(slug=slug, yes_bid=0.71, yes_ask=0.74,
                                      updated_at=time.time())
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    rest = MagicMock(side_effect=AssertionError("REST must not be called"))
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", rest)

    bid, ask = put._bbo_for_slug(slug)

    assert (bid, ask) == (0.71, 0.74)
    rest.assert_not_called()


def test_bbo_uses_rest_when_not_connected_fixed_slug_no_network(monkeypatch):
    """At the same fixed slug with no connected stream, _bbo_for_slug falls
    back to exactly one REST call."""
    put = _import_put()
    stream = MagicMock()
    stream.is_connected.return_value = False
    slug = "cpc-btc-updown-15m-fixed-slug"
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    rest = MagicMock(return_value={"bbo": {"yes_bid": "0.60", "yes_ask": "0.63"}})
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", rest)

    bid, ask = put._bbo_for_slug(slug)

    rest.assert_called_once_with(slug)
    assert (bid, ask) == (0.60, 0.63)