"""Dry-run-only Yahoo Finance futures proxy for commodity brackets."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

log = logging.getLogger("cmdty_stack.yahoo_proxy")

YAHOO_TICKERS: Dict[str, str] = {
    "SILVER": "SI=F",
    "WTI": "CL=F",
    "CRUDE": "CL=F",
    "NATGAS": "NG=F",
    "BRENT": "BZ=F",
    "COPPER": "HG=F",
    "PLATINUM": "PL=F",
}


@dataclass(frozen=True)
class YahooProxyPrice:
    symbol: str
    yahoo_ticker: str
    price: float
    publish_time: int
    age_s: float
    source: str = "yahoo_chart"
    futures_proxy: bool = True


def parse_chart_response(
    symbol: str,
    yahoo_ticker: str,
    payload: object,
    *,
    now_ts: Optional[float] = None,
    max_age_s: float = 300.0,
) -> Optional[YahooProxyPrice]:
    now = time.time() if now_ts is None else now_ts
    try:
        result = payload["chart"]["result"][0]
        meta = result["meta"]
        price = float(meta["regularMarketPrice"])
        publish_time = int(meta["regularMarketTime"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    if price <= 0.0 or publish_time <= 0:
        return None
    age_s = max(0.0, now - float(publish_time))
    if age_s > max_age_s:
        return None

    return YahooProxyPrice(
        symbol=symbol,
        yahoo_ticker=yahoo_ticker,
        price=price,
        publish_time=publish_time,
        age_s=age_s,
    )


class YahooFuturesProxy:
    def __init__(
        self,
        *,
        timeout_s: float = 5.0,
        ttl_s: float = 60.0,
        max_age_s: float = 300.0,
    ) -> None:
        self.timeout_s = float(timeout_s)
        self.ttl_s = float(ttl_s)
        self.max_age_s = float(max_age_s)
        self._cache: Dict[str, Tuple[float, YahooProxyPrice]] = {}

    def get_latest_price(
        self,
        symbol: str,
        *,
        now_ts: Optional[float] = None,
    ) -> Optional[YahooProxyPrice]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")
        ticker = YAHOO_TICKERS.get(sym)
        if not ticker:
            return None

        now = time.time() if now_ts is None else now_ts
        cached = self._cache.get(sym)
        if cached is not None and (now - cached[0]) <= self.ttl_s:
            return cached[1]

        query = urllib.parse.urlencode({
            "interval": "1m",
            "range": "1d",
        })
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker, safe='')}?{query}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (compatible; HydrogenBot/1.0)",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            ValueError,
        ) as exc:
            log.warning(
                "yahoo proxy http error symbol=%s ticker=%s err=%s",
                sym,
                ticker,
                exc,
            )
            return None

        parsed = parse_chart_response(
            sym,
            ticker,
            payload,
            now_ts=now,
            max_age_s=self.max_age_s,
        )
        if parsed is not None:
            self._cache[sym] = (now, parsed)
        return parsed
