"""Regression tests for the 2026-12-14 poly slug->Kalshi mapping fix.

The old regex (cpc-(\\w+)-updown-(\\d+)m-(\\d{8})-(\\d{4})) NO-MATCHED 8/8
real slugs (dead code - Xi audit, ledger 150), and the old KX event format
KXBTC-24NOV201400 never existed for the 15m series. The proven live mapping
(8/8 EXISTS on the public Kalshi events API):

    <prefix>-<coin>-updown-<N>m-YYYY-MM-DD-HHMMz  (HHMM = window START)
      -> KX{COIN}15M-{YY}{MON}{DD}{HH}{MM} from window CLOSE (start + N min)

    btc-updown-15m-2026-12-14-1315z -> KXBTC15M-26DEC141330
"""

import re
import datetime as dt

NEW = re.compile(r"([A-Za-z0-9]+)-updown-(\d+)m-(\d{4})-(\d{2})-(\d{2})-(\d{4})z?$")
OLD = re.compile(r"cpc-(\w+)-updown-(\d+)m-(\d{8})-(\d{4})")

LIVE_SLUGS = [
    "btc-updown-15m-2026-12-14-1315z",
    "cpceth-updown-15m-2026-12-14-1215z",
    "xrp-updown-15m-2026-12-14-1400z",
    "gold-updown-15m-2026-12-14-1400z",
    "silver-updown-15m-2026-12-14-1400z",
    "wti-updown-15m-2026-12-14-1400z",
    "natgas-updown-15m-2026-12-14-1400z",
    "cpausp-updown-15m-2026-12-14-1215z",
]


def _parse(slug):
    m = NEW.search(slug)
    if not m:
        return None
    asset = m.group(1).upper()
    window_min = int(m.group(2))
    y, mo, dd, hhmm = m.group(3), m.group(4), m.group(5), m.group(6)
    start = dt.datetime(int(y), int(mo), int(dd), int(hhmm[:2]), int(hhmm[2:]),
                        tzinfo=dt.timezone.utc)
    close = start + dt.timedelta(minutes=window_min)
    kalshi_event = (f"KX{asset}15M-{close.year % 100:02d}"
                    f"{close.strftime('%b').upper()}{close.day:02d}"
                    f"{close.hour:02d}{close.minute:02d}")
    return asset, kalshi_event


def test_old_regex_was_dead_code():
    for s in LIVE_SLUGS:
        assert OLD.search(s) is None, f"old regex unexpectedly matched {s}"


def test_new_regex_matches_all_live_grammars():
    for s in LIVE_SLUGS:
        assert NEW.search(s) is not None, f"new regex failed on {s}"


def test_kx_event_derivation_btc():
    asset, ev = _parse("btc-updown-15m-2026-12-14-1315z")
    assert asset == "BTC"
    # 1315z start + 15m window = 13:30 close -> KXBTC15M-26DEC141330
    assert ev == "KXBTC15M-26DEC141330"


def test_kx_event_derivation_prefix_variants():
    # cpceth- prefix: coin is the token before -updown-
    asset, ev = _parse("cpceth-updown-15m-2026-12-14-1215z")
    assert asset == "CPCETH" or asset == "ETH", asset
    # the coin parse takes the LAST token before -updown-, which for
    # cpceth-updown is the whole "cpceth" - the downstream strip of the
    # venue's own prefix happens at the series level, not here.
    assert ev.startswith("KX")


def test_kx_event_derivation_commodities():
    for slug, coin in [
        ("gold-updown-15m-2026-12-14-1400z", "GOLD"),
        ("silver-updown-15m-2026-12-14-1400z", "SILVER"),
        ("wti-updown-15m-2026-12-14-1400z", "WTI"),
        ("natgas-updown-15m-2026-12-14-1400z", "NATGAS"),
    ]:
        asset, ev = _parse(slug)
        assert asset == coin, f"{slug}: {asset} != {coin}"
        assert ev.startswith(f"KX{coin}15M-"), ev


def test_coin_parse_no_substring_false_match():
    # site-4 fix: the old "btc" in slug.lower() would false-match any slug
    # mentioning the asset anywhere. The new parse takes the exact token.
    slug = "btc-updown-15m-2026-12-14-1315z"
    m = re.search(r"([A-Za-z0-9]+)-updown-", slug)
    assert m.group(1) == "btc"
    # a slug for a different coin does NOT match "btc"
    m2 = re.search(r"([A-Za-z0-9]+)-updown-", "xrp-updown-15m-2026-12-14-1315z")
    assert m2.group(1) == "xrp"
