"""2026-12-14 universe expansion: all 53 Kalshi 15m series enabled.

Regression guards for the operator directive "enable all 15m Kalshi and
Polymarket US markets, not just crypto":
- every enabled series resolves to an asset in gates.asset_for (gate0 must
  never say "unsupported underlying" for an enabled series);
- every enabled series parses to a known asset in risk.market_asset (the
  exposure bookkeeping must not silently skip it);
- config.TARGET_SERIES covers the full set.

Non-crypto assets have NO spot feed yet: gate5 fails closed on them (spot
missing) until a feed exists. That is the measured next constraint, not
something this expansion bypasses.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import gates
import risk
from market_finder import MarketInfo
from datetime import datetime, timezone, timedelta

KX_SERIES_15M = {
    "KX10YRRATE15M", "KX2YRRATE15M", "KX30YRRATE15M", "KX5YRRATE15M",
    "KXADA15M", "KXAUDUSD15M", "KXBCH15M", "KXBNB15M", "KXBRENT15M",
    "KXBTC15M", "KXCOFFEE15M", "KXCOPPER15M", "KXCRYPTOCOMP15M",
    "KXCRYPTOLEAD15M", "KXDJIA15M", "KXDOGE15M", "KXETH15M",
    "KXEURUSD15M", "KXGBPUSD15M", "KXGOLD15M", "KXHYPE15M", "KXINX15M",
    "KXKPOWMID15M", "KXNATGAS15M", "KXNDQ15M", "KXNEAR15M",
    "KXPALLADIUM15M", "KXPLATINUM15M", "KXSILVER15M", "KXSOL15M",
    "KXTON15M", "KXUSDCAD15M", "KXUSDCNH15M", "KXUSDCNY15M",
    "KXUSDCZK15M", "KXUSDHKD15M", "KXUSDHUF15M", "KXUSDIDR15M",
    "KXUSDINR15M", "KXUSDJPY15M", "KXUSDKRW15M", "KXUSDMXN15M",
    "KXUSDMYR15M", "KXUSDPHP15M", "KXUSDPLN15M", "KXUSDSGD15M",
    "KXUSDTHB15M", "KXUSDTRY15M", "KXUSDTWD15M", "KXUSDZAR15M",
    "KXWTI15M", "KXXRP15M", "KXZEC15M",
}


def test_target_series_covers_all_kalshi_15m():
    missing = KX_SERIES_15M - set(config.TARGET_SERIES)
    assert not missing, f"TARGET_SERIES missing {sorted(missing)}"


def test_asset_for_resolves_every_enabled_series():
    # gate0 uses gates.asset_for; an enabled series must never be
    # "unsupported underlying".
    unresolved = [s for s in config.TARGET_SERIES
                  if gates.asset_for(_market_for(s)) is None]
    assert not unresolved, f"asset_for returned None for {sorted(unresolved)}"


def test_risk_market_asset_buckets_every_enabled_series():
    # The exposure snapshot uses risk.market_asset + _KNOWN_ASSETS; a series
    # that parses outside the known set is silently skipped in bookkeeping.
    unknown = []
    for s in config.TARGET_SERIES:
        asset = risk.market_asset(_market_for(s).ticker)
        if asset not in risk._KNOWN_ASSETS:
            unknown.append((s, asset))
    assert not unknown, f"market_asset buckets outside _KNOWN_ASSETS: {unknown}"


def test_risk_market_asset_uses_underlying_not_kx_prefix():
    mismatches = {}
    for s in config.TARGET_SERIES:
        expected = gates.SERIES_ASSET[s]
        if expected.endswith("YRRATE"):
            expected = "KX"
        actual = risk.market_asset(_market_for(s).ticker)
        if actual != expected:
            mismatches[s] = (expected, actual)
    assert not mismatches, f"wrong exposure buckets: {mismatches}"


def _market_for(series: str):
    return MarketInfo(
        ticker=f"{series}-26DEC140000-00", series=series,
        close_time=datetime.now(timezone.utc) + timedelta(minutes=8),
        strike=100.0, strike_type="greater",
        yes_bid=74, yes_ask=76, no_bid=24, no_ask=26,
        yes_liquidity=100, no_liquidity=100,
    )
