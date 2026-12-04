"""The queue_positions client method (research batch 41's landing): a
read-only authenticated read of the venue's own price-time-priority queue
accounting, which is the ground truth the simulator's inferred queue is
calibrated against.
"""
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[1]

SPEC = importlib.util.spec_from_file_location(
    "kalshi_client_ut", REPO / "kalshi_client.py")
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

FIXTURE = {
    "queue_positions": [
        {"order_id": "ord-1", "queue_position": 437, "market_ticker":
         "KXBTC15M-26DEC041215-15"},
        {"order_id": "ord-2", "queue_position": 0,
         "market_ticker": "KXBTC15M-26DEC041215-15"},
    ]
}


def _client():
    c = MOD.KalshiClient.__new__(MOD.KalshiClient)
    return c


def test_hits_the_documented_endpoint():
    c = _client()
    with patch.object(c, "_request", return_value=FIXTURE) as rq:
        out = c.get_queue_positions()
    rq.assert_called_once_with("GET", "/portfolio/orders/queue_positions")
    assert out == FIXTURE["queue_positions"]
    assert out[0]["queue_position"] == 437      # contracts ahead of the order
    assert out[1]["queue_position"] == 0         # front of queue


def test_tolerates_the_orders_key_and_bare_lists():
    c = _client()
    with patch.object(c, "_request", return_value={"orders": FIXTURE["queue_positions"]}):
        assert c.get_queue_positions() == FIXTURE["queue_positions"]
    with patch.object(c, "_request", return_value=FIXTURE["queue_positions"]):
        assert c.get_queue_positions() == FIXTURE["queue_positions"]


def test_an_empty_book_is_an_empty_list_not_an_error():
    c = _client()
    with patch.object(c, "_request", return_value={"queue_positions": []}):
        assert c.get_queue_positions() == []
    with patch.object(c, "_request", return_value={}):
        assert c.get_queue_positions() == []


def test_read_only_by_construction():
    """Read-only means read-only: no verb but GET exists in this method's
    request call, and the module exposes no order/cancel call from it."""
    src = (REPO / "kalshi_client.py").read_text()
    body = src.split("def get_queue_positions", 1)[1].split("def ", 1)[0]
    assert '"GET"' in body
    for verb in ('"POST"', '"PUT"', '"DELETE"'):
        assert verb not in body