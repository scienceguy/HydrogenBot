"""Unified commodity spot oracle with fail-closed semantics."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Optional

from .twelve_data import TwelveDataSpot
from .yahoo_proxy import YahooFuturesProxy

DEFAULT_SYMBOLS = (
    "SILVER",
    "WTI",
    "CRUDE",
    "NATGAS",
    "BRENT",
    "COPPER",
    "PLATINUM",
)


@dataclass(frozen=True)
class SpotQuote:
    symbol: str
    price: float
    source: str
    publish_time: int
    age_s: float
    conf: Optional[float]
    futures_proxy: bool


class CommodityOracle:
    def __init__(
        self,
        *,
        twelve_data: Optional[TwelveDataSpot] = None,
        yahoo: Optional[YahooFuturesProxy] = None,
        dry_run: bool = True,
    ) -> None:
        self.twelve_data = twelve_data if twelve_data is not None else TwelveDataSpot()
        self.yahoo = yahoo if yahoo is not None else YahooFuturesProxy()
        self.dry_run = bool(dry_run)

    def get_spot(
        self,
        symbol: str,
        *,
        now_ts: Optional[float] = None,
    ) -> Optional[SpotQuote]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")

        td_quote = self.twelve_data.get_latest_price(sym, now_ts=now_ts)
        if td_quote is not None:
            return SpotQuote(
                symbol=sym,
                price=td_quote.price,
                source=td_quote.source,
                publish_time=td_quote.publish_time,
                age_s=td_quote.age_s,
                conf=None,
                futures_proxy=td_quote.futures_proxy,
            )

        if self.dry_run:
            yahoo_quote = self.yahoo.get_latest_price(sym, now_ts=now_ts)
            if yahoo_quote is not None:
                return SpotQuote(
                    symbol=sym,
                    price=yahoo_quote.price,
                    source=yahoo_quote.source,
                    publish_time=yahoo_quote.publish_time,
                    age_s=yahoo_quote.age_s,
                    conf=None,
                    futures_proxy=True,
                )
        return None

    def snapshot(
        self,
        symbols: Iterable[str] = DEFAULT_SYMBOLS,
        *,
        now_ts: Optional[float] = None,
    ) -> Dict[str, dict]:
        ts = time.time() if now_ts is None else now_ts
        quotes: Dict[str, Optional[dict]] = {}
        for symbol in symbols:
            quote = self.get_spot(symbol, now_ts=ts)
            quotes[symbol] = asdict(quote) if quote is not None else None
        return {
            "generated_at": ts,
            "dry_run": self.dry_run,
            "quotes": quotes,
        }


def write_snapshot_atomic(path: str, payload: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".cmdty_snap_",
        suffix=".tmp",
        dir=directory,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
