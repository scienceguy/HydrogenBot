"""HydrogenBot commodity spot oracle."""

from .oracle import CommodityOracle, SpotQuote, DEFAULT_SYMBOLS
from .twelve_data import TwelveDataSpot
from .yahoo_proxy import YahooFuturesProxy

__all__ = [
    "CommodityOracle",
    "DEFAULT_SYMBOLS",
    "SpotQuote",
    "TwelveDataSpot",
    "YahooFuturesProxy",
]
