"""
predict_fun_client.py - read-only client for Predict.fun prediction markets API.

REST: GET {config.PREDICT_FUN_BASE_URL}/markets
WebSocket: {config.PREDICT_FUN_WS_URL} with x-api-key header, topic predictOrderbook/{marketId}

Read-only by construction: this module exposes no order-placement,
order-cancel or order-replace method. Live orders remain an operator-gated
action outside this repo path.

Credential precedence: PREDICT_FUN_API_KEY env -> ~/.secrets/bw/predict_fun_api.json -> "".
Defaults to testnet (api-testnet.predict.fun) which needs no API key for market data.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
from pathlib import Path
from typing import Optional

import requests
import websockets

import config

log = logging.getLogger(__name__)

BASE_URL = config.PREDICT_FUN_BASE_URL
WS_URL = "wss://ws.predict.fun/ws"

_BW_DIR = Path(os.environ.get("BW_DIR", str(Path.home() / ".secrets/bw")))
_BW_API_KEY_FILE = _BW_DIR / "predict_fun_api.json"


def _load_api_key() -> str:
    """Resolve Predict.fun API key: env -> BW mirror -> "".

    Never logs the resolved value.
    """
    env_value = os.environ.get("PREDICT_FUN_API_KEY", "")
    if env_value:
        return env_value
    if _BW_API_KEY_FILE.exists():
        try:
            mode = stat.S_IMODE(_BW_API_KEY_FILE.stat().st_mode)
            if mode & 0o077:
                log.warning("Refusing insecure Predict.fun credential file %s", _BW_API_KEY_FILE)
                return ""
            data = json.loads(_BW_API_KEY_FILE.read_text())
            return data.get("value", "") or ""
        except (json.JSONDecodeError, OSError):
            return ""
    return ""


class PredictFunClient:
    """Read-only client for Predict.fun prediction markets."""

    def __init__(self, api_key: str = ""):
        self._api_key = api_key or _load_api_key()
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self._ws_price_cache: dict[str, float] = {}
        self._ws_lock = threading.Lock()
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_stop = threading.Event()

    # -- Markets --------------------------------------------------------------

    def get_markets(self, market_variant: str = "") -> list[dict]:
        """GET /markets - list all prediction markets. Read-only.

        Args:
            market_variant: Optional filter for market variant (e.g., "CRYPTO_UP_DOWN" for crypto up/down markets).
                            Empty string returns all markets.
        """
        params = {}
        if market_variant:
            params["marketVariant"] = market_variant
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        resp = self.session.get(f"{BASE_URL}/markets", params=params, headers=headers, timeout=10)
        if resp.status_code != 200:
            raise RuntimeError(f"GET /markets: {resp.status_code} {resp.text[:200]}")
        return resp.json()

    def get_crypto_markets(self) -> list[dict]:
        """GET /markets?marketVariant=CRYPTO_UP_DOWN - fetch only crypto up/down markets.

        Returns markets with marketType ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW for crypto assets.
        """
        return self.get_markets(market_variant="CRYPTO_UP_DOWN")

    def get_market(self, market_id: str) -> dict | None:
        """GET /markets/{id} - single market detail. Read-only."""
        resp = self.session.get(f"{BASE_URL}/markets/{market_id}", timeout=10)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"GET /markets/{market_id}: {resp.status_code} {resp.text[:200]}")
        return resp.json()

    # -- WebSocket orderbook --------------------------------------------------

    def _ws_connect(self, market_ids: list[str]) -> None:
        """Background WebSocket thread: subscribe to orderbook topics.

        Each market_id gets topic web3_prediction_orderbook_{marketId}.
        Prices are cached in _ws_price_cache for the dry trader to read.
        """
        api_key = self._api_key
        extra_headers = {"x-api-key": api_key} if api_key else {}
        try:
            import websockets  # noqa: F401  (checked at import above)
        except ImportError:
            log.warning("websockets not installed — Predict.fun WS orderbook disabled")
            return

        topics = [f"web3_prediction_orderbook_{mid}" for mid in market_ids]
        subscription = {"op": "subscribe", "topics": topics}

        async def _run():
            async with websockets.connect(
                WS_URL,
                additional_headers=extra_headers,
                open_timeout=10,
                close_timeout=10,
                ping_interval=20,
            ) as ws:
                await ws.send(json.dumps(subscription))
                log.info("Predict.fun WS subscribed to %d topics", len(topics))
                async for raw in ws:
                    if self._ws_stop.is_set():
                        break
                    try:
                        msg = json.loads(raw)
                        topic = msg.get("topic", "")
                        data = msg.get("data", {})
                        if topic.startswith("web3_prediction_orderbook_"):
                            mid = topic.split("_", 3)[-1]
                            best_bid = data.get("best_bid")
                            best_ask = data.get("best_ask")
                            if best_bid is not None:
                                with self._ws_lock:
                                    self._ws_price_cache[mid] = float(best_bid)
                    except Exception as e:
                        log.debug("Predict.fun WS message parse error: %s", type(e).__name__)

        def _thread_target():
            import asyncio
            asyncio.run(_run())

        self._ws_thread = threading.Thread(target=_thread_target, daemon=True)
        self._ws_thread.start()

    def stop_ws(self) -> None:
        """Signal the WebSocket thread to stop."""
        self._ws_stop.set()

    def get_ws_price(self, market_id: str) -> Optional[float]:
        """Return the latest WS-cached best bid for a market, or None."""
        with self._ws_lock:
            return self._ws_price_cache.get(market_id)
