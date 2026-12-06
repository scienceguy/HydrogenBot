#!/usr/bin/env python3
"""Discovery-driven 15-minute universe across both venues (cold path, 60s poll).

Why it exists: the hardcoded ticker lists in the directives go stale. Probed
live 2026-12-05, Kalshi lists 53 fifteen_minute series, of which 13 had an
open 15M market right now (crypto plus WTI/BRENT/NATGAS), while KXGOLD15M
exists with settled history but no open market today. A hardcoded list
silently starves or mis-routes. Every number in the snapshot comes from a
venue response; an empty response is a recorded empty set, never a guess.

Settlement-index provenance (measured 2026-12-05): every index comes from the
venue's own records, never from convention. Kalshi's GET /markets (filtered
by series_ticker) carries rules_primary, which names the exact index per
series (e.g. KXSOL15M: "CF Benchmarks' SOLUSDRTI"; KXWTI15M: "Pyth PYTHOIL"),
and GET /series carries settlement_sources (name + feed URL). KXBTC15M -> BRTI and
KXETH15M -> ETHUSD_RTI are confirmed there against the settlement recorder's
verified pairs; Polymarket US 15M indices are the documented ones from
docs/POLY_US_MARKETS.md. A series whose index is not venue-declared resolves to
UNKNOWN with a recorded basis - that is the RedStone-primary risk and it must
be visible, not implied.

Session-gate provenance (measured 2026-12-05): the gate is data-driven from
the venue's own per-series status - an open 15M market window covering now is
the venue reporting it is trading that series now. Measured from the venue's
full market catalogue (WTI/NATGAS back to 2026-09-28, BRENT to 2026-10-21):
the "Crypto & Commodities" shard trades Sun 18:00 ET -> Sat 00:00 ET
continuously INCLUDING the 17:00-18:00 ET break and Friday past 17:00 ET, with
a recurring Thursday 03:00-05:00 ET halt on every sampled Thursday. The CME
Globex calendar is only the fallback when the venue reports nothing.

Pure functions (is_fifteen_min_market, parse_kalshi_series, cme_session_open,
session_open, settlement_index_for, windows_overlap, classify,
index_from_market_rules, index_from_series_record) take no wall-clock and no
network, so they are unit-testable with frozen times and fake payloads.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

log = logging.getLogger(__name__)

POLL_SEC = 60
FIFTEEN_MIN_SEC = 900
SETTLEMENT_CUTOFF_SEC = 180
DEFAULT_OUT = Path("/tmp/opencode/collected/universe/universe_snapshot.json")

ET = timezone.utc  # placeholder replaced by ZoneInfo at runtime, see _et_now
CME_BREAK_START_SEC = 17 * 3600          # 17:00 ET daily settlement break start
CME_BREAK_END_SEC = 18 * 3600            # 17:00-18:00 ET daily break
FRIDAY = 4                               # datetime.weekday(): Mon=0 .. Sun=6
SATURDAY = 5
SUNDAY = 6

# Verified settlement pairs (scripts/settlement_recorder.py SERIES_COINS),
# re-confirmed 2026-12-05 against venue market rules_primary.
KALSHI_SETTLEMENT_INDEX = {
    "KXBTC15M": "BRTI",
    "KXETH15M": "ETHUSD_RTI",
}
# Venue-declared origin strings recorded in the snapshot.
ORIGIN_RULES = "rules_primary@GET /markets?series_ticker={ticker}"
ORIGIN_SERIES = "settlement_sources@GET /series"
# Documented resolution sources (docs/POLY_US_MARKETS.md, CF Benchmarks).
POLY_SETTLEMENT_INDEX = {
    "btc": "BRTI",
    "eth": "ETHUSD_RTI",
    "sol": "SOLUSD_RTI",
    "xrp": "XRPUSD_RTI",
}
UNKNOWN = "UNKNOWN"

# -- Settlement index resolution from the venue's own fields -----------------
# Verbatim venue strings measured 2026-12-05 (see tests for the samples):
#   "CF Benchmarks' SOLUSDRTI"        -> SOLUSD_RTI
#   "1-minute Pyth PYTHOIL candlestick" -> PYTHOIL
#   "Pyth Network" (FX rules)         -> no feed symbol, resolved only if
#                                        settlement_sources URL carries one.
_CFB_RE = re.compile(r"CF\s+Benchmarks['\u2019]?\s+([A-Z0-9]{2,})")
_PYTH_RE = re.compile(r"\bPyth\s+([A-Z][A-Z0-9/]*)\b")
_FEED_PATH_RE = re.compile(r"/explore/([^?]+)")
_KPOW_RE = re.compile(r"Kalshi American Power Index|\(KPOW Midterms\)")
_SP500_RE = re.compile(r"S&P 500 index, as calculated by S&P Dow Jones Indices")
_BASKET_RE = re.compile(r"highest return out of (.{5,200}?) from", re.S)
_BASKET_COIN_RE = re.compile(r"\b([A-Z]{2,5})\b")
# Coins whose CF Benchmarks index is not <COIN>USDRTI (BTC rules read "BRTI").
_CFB_SHORT_ALIAS = {"BTC": "BRTI"}


def _cfb_alias(token: str) -> str:
    """ETHUSDRTI -> ETHUSD_RTI (the recorder/WS feed form); BRTI unchanged."""
    if token.endswith("USDRTI") and len(token) > len("USDRTI"):
        return token[:-len("RTI")] + "_" + token[-len("RTI"):]
    return token


def _basket_index(rule_part: str) -> str | None:
    coins = []
    for m in _BASKET_COIN_RE.finditer(rule_part):
        tok = m.group(1)
        alias = _CFB_SHORT_ALIAS.get(tok, "%sUSDRTI" % tok)
        known = alias in _CFB_SHORT_ALIAS.values() or alias.endswith("USDRTI")
        if known and alias not in coins:
            coins.append(alias)
    if len(coins) < 2:
        return None
    return "BASKET:" + "+".join(_cfb_alias(c) for c in coins)


def index_from_market_rules(rules_primary) -> tuple[str | None, str]:
    """(index, origin) from a venue market's rules_primary field, else (None, "")."""
    if not rules_primary or not isinstance(rules_primary, str):
        return None, ""
    m = _CFB_RE.search(rules_primary)
    if m:
        return _cfb_alias(m.group(1)), ORIGIN_RULES
    if _SP500_RE.search(rules_primary):
        return "S&P_500_(S&P_DJI)", ORIGIN_RULES
    m = _PYTH_RE.search(rules_primary)
    # venue index names are all-caps; "published by Pyth Network" names none
    if m and m.group(1) == m.group(1).upper():
        return m.group(1), ORIGIN_RULES
    if _KPOW_RE.search(rules_primary):
        return "KPOW_Midterms", ORIGIN_RULES
    m = _BASKET_RE.search(rules_primary)
    if m:
        basket = _basket_index(m.group(1))
        if basket:
            return basket, ORIGIN_RULES
    return None, ""


def index_from_series_record(series: dict) -> tuple[str | None, str, str]:
    """(index, origin, basis) from GET /series settlement_sources name + URL."""
    sources = series.get("settlement_sources") or []
    if not isinstance(sources, list) or not sources:
        return None, "", "GET /series returned no settlement_sources"
    names, feeds = [], []
    for src in sources:
        if not isinstance(src, dict):
            continue
        name = str(src.get("name") or "")
        url = str(src.get("url") or "")
        if name:
            names.append(name)
        m = _FEED_PATH_RE.search(url)
        if m:
            feeds.append(urllib.parse.unquote(m.group(1)))
    if feeds:
        return feeds[0], ORIGIN_SERIES, ""
    agency = "; ".join(names) if names else "unnamed"
    return (None, "", "%s: venue names source %r but declares no index feed "
                    "(settlement_sources@GET /series)" % (ORIGIN_SERIES, agency))

# 15M markets on Kalshi settle against these venue-declared sources; until a
# series is verified against a recorded index print it stays UNKNOWN.
CME_TRADED_CATEGORIES = ("Commodities", "Financials", "Elections")


def _iso_ts(value) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def is_fifteen_min_market(market: dict) -> bool:
    """True only for a 900s window; a 5m/1h/1d market is excluded.

    Primary test is the venue's own open/close times. If they are missing or
    unparseable the ticker/slug family tag decides (KX...15M / -updown-15m-).
    """
    open_s = _iso_ts(market.get("open_time"))
    close_s = _iso_ts(market.get("close_time"))
    if open_s is None or close_s is None:
        return _family_says_15m(market.get("ticker") or market.get("slug") or "")
    return (close_s - open_s) == FIFTEEN_MIN_SEC


def _family_says_15m(name: str) -> bool:
    low = name.lower()
    return "15m" in low and "5m" not in low.replace("15m", "")


def parse_kalshi_series(series_ticker: str) -> tuple[str, str]:
    """KXBTC15M -> ("BTC", "CRYPTO"); KXWTI15M -> ("WTI", "COMMODITY")."""
    base = (series_ticker or "").upper()
    if base.startswith("KX"):
        base = base[2:]
    if base.endswith("15M"):
        base = base[: -len("15M")]
    asset_class = "CRYPTO" if base in _CRYPTO_SYMBOLS else "CME_TRADED"
    return base, asset_class


_CRYPTO_SYMBOLS = {
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "NEAR", "ZEC",
    "ADA", "BCH", "TON", "CRYPTOCOMP", "CRYPTOLEAD",
}


def cme_session_open(now_et: datetime) -> bool:
    """CME Globex: Sun 18:00 ET - Fri 17:00 ET, daily 17:00-18:00 ET break,
    and a 3-minute pre-settlement cutoff (SETTLEMENT_CUTOFF_SEC).

    Pure function of wall-clock ET only.
    """
    weekday = now_et.weekday()
    secs = now_et.hour * 3600 + now_et.minute * 60 + now_et.second
    if weekday == SATURDAY:
        return False
    if weekday == SUNDAY:
        return secs >= CME_BREAK_END_SEC
    if weekday == FRIDAY and secs >= CME_BREAK_START_SEC:
        return False
    if CME_BREAK_START_SEC - SETTLEMENT_CUTOFF_SEC <= secs < CME_BREAK_END_SEC:
        return False
    return True


def session_open(asset_class: str, now_et: datetime,
                 venue_windows: list | None = None) -> bool:
    """Data-driven session gate.

    venue_windows is the venue's own per-series status: the (open, close)
    epoch pairs of that series' open 15M markets, or None for a market the
    venue reports active but whose window cannot be mapped (fail open).
    * CRYPTO is ungated - measured 2026-12-05: KXBTC15M lists 288 windows
      Sat 00:00Z -> Sun 24:00Z and every weekday hour, so the venue runs it
      24/7 and the model's assumption costs nothing.
    * venue_windows is None (no market data reached us): CME Globex calendar.
    * otherwise the gate is the venue's report: an open window covering now.
      This is what un-blocks WTI/BRENT/NATGAS in the 17:00-18:00 ET break and
      on Friday evenings, where the CME calendar says closed but the venue
      traded (measured: 121,832 / 236,308 contracts in those windows).
    """
    if asset_class == "CRYPTO":
        return True
    if venue_windows is None:
        return cme_session_open(now_et)
    if any(w is None for w in venue_windows):
        # venue reports an active market we cannot map to a session: fail
        # open, because blocking a live market on an assumption is the worse
        # error for a quoting gate.
        return True
    now = now_et.timestamp()
    return any(w[0] <= now < w[1] for w in venue_windows)


def settlement_index_for(underlying: str, series_ticker: str, venue: str,
                         resolved: str | None = None) -> str:
    """Resolved settlement index, or UNKNOWN when nothing verifies it.

    resolved is the venue-resolved index for series_ticker (market
    rules_primary, else settlement_sources); the recorder-verified table and
    then UNKNOWN remain the fallback chain.
    """
    if venue == "kalshi":
        if resolved:
            return resolved
        return KALSHI_SETTLEMENT_INDEX.get(series_ticker, UNKNOWN)
    return POLY_SETTLEMENT_INDEX.get(underlying.lower(), UNKNOWN)


def resolve_series_index(series: dict, markets: list) -> dict:
    """Resolve one Kalshi series' settlement index from venue data only.

    Priority: an open 15M market's rules_primary, then any settled market's
    rules_primary, then the series record's settlement_sources. Returns
    {"index", "origin", "basis"}; index is UNKNOWN with a basis saying exactly
    what the venue does and does not declare.
    """
    for market in markets or []:
        idx, src = index_from_market_rules(market.get("rules_primary"))
        if idx:
            return {"index": idx, "origin": src.format(ticker=series.get("ticker", "")),
                    "basis": ""}
    idx, src, why = index_from_series_record(series)
    if idx:
        return {"index": idx, "origin": src, "basis": ""}
    return {"index": UNKNOWN, "origin": "", "basis": why}


def _venue_status_windows(side: dict) -> list:
    """The venue's per-series status for the session gate: the (open, close)
    epoch pairs of that series' open 15M market windows. None marks a listed
    market whose window cannot be mapped (fail open), None marks no data.
    """
    if not side or not side.get("venue_markets"):
        return []
    windows = [tuple(w) for w in side.get("windows") or []]
    listed = len(set(side.get("venue_markets") or []))
    if len(windows) < listed:
        # venue lists a market our parser has no window for: unmappable,
        # so the gate must fail open rather than trust the CME calendar.
        windows.append(None)  # type: ignore[arg-type]
    return windows


def windows_overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]

# -- Venue fetchers (read-only, public endpoints; no order path) ------------

POLY_MARKETS_URL = "https://gateway.polymarket.us/v1/markets"
POLY_PAGE_LIMIT = 500
POLY_MAX_PAGES = 4


def _et_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return datetime.now(timezone.utc)


def fetch_kalshi_universe(client, series_limit: int = 1000) -> tuple[list, list, dict]:
    """(series, open 15M markets, resolved settlement index per series).

    Returns the fifteen_minute series catalogue (that is how a series with no
    open market today stays visible) and every open market that passes the
    900s filter. Per-series market queries keep exchange_index routing
    correct for the crypto 15M shard.

    The third value resolves each series' settlement index from venue data:
    the open markets already fetched carry rules_primary, which names the
    index; a series with no open market gets one settled market's
    rules_primary (same field, same endpoint); the series record's
    settlement_sources is the last resort. A series that never listed a
    market resolves to UNKNOWN with the venue's exact wording as the basis.
    """
    series = [
        s for s in (client.get_series(limit=series_limit) or [])
        if s.get("frequency") == "fifteen_min"
        and "TEST" not in (s.get("ticker") or "").upper()
    ]
    markets: list[dict] = []
    resolved: dict[str, dict] = {}
    for s in sorted(series, key=lambda x: x.get("ticker") or ""):
        ticker = s.get("ticker")
        if not ticker:
            continue
        rule_markets: list[dict] = []
        try:
            for m in client.get_markets(series_ticker=ticker, status="open",
                                        limit=100) or []:
                rule_markets.append(m)
                # the venue's own resolution rule travels with the market
                m.setdefault("rules_primary", "")
                m.setdefault("rules_secondary", "")
                if is_fifteen_min_market(m):
                    markets.append(m)
        except Exception as e:  # one bad series must not void the snapshot
            log.warning("kalshi markets %s failed: %s", ticker, type(e).__name__)
        if not rule_markets:
            # Dormant series (GOLD case): the venue's settled markets carry the
            # same rules_primary field; one call keeps the index resolvable.
            try:
                rule_markets = client.get_markets(series_ticker=ticker,
                                                  status="settled",
                                                  limit=1) or []
            except Exception as e:
                log.warning("kalshi settled %s failed: %s", ticker, type(e).__name__)
                rule_markets = []
        resolved[ticker] = resolve_series_index(s, rule_markets)
    return series, markets, resolved


def fetch_poly_us_markets() -> list:
    """Open crypto markets from the Polymarket US public gateway.

    Same endpoint the poly_us recorder pages (read-only, no auth, no orders).
    polymarket_us_client is kept read-only per AGENTS.md 11.
    """
    out: list[dict] = []
    for page in range(POLY_MAX_PAGES):
        url = "%s?closed=false&categories=crypto&limit=%d&offset=%d" % (
            POLY_MARKETS_URL, POLY_PAGE_LIMIT, page * POLY_PAGE_LIMIT)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "universe-discovery/1"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            log.warning("poly gateway page %d failed: %s", page, type(e).__name__)
            break
        batch = payload.get("markets") or []
        out.extend(batch)
        if len(batch) < POLY_PAGE_LIMIT:
            break
    return [m for m in out
            if m.get("slug") and not m.get("closed") and m.get("active", True)
            and _family_says_15m(str(m.get("slug")))]


def _series_to_universe(series: list, markets: list) -> dict:
    """Group a venue's open 15M markets by underlying."""
    by_underlying: dict[str, dict] = {}
    for m in markets:
        ticker = m.get("ticker") or m.get("slug") or ""
        underlying, asset_class = parse_kalshi_series(_kalshi_series_of(m, series))
        slot = by_underlying.setdefault(
            underlying,
            {"asset_class": asset_class, "venue_markets": [], "series": set(),
             "windows": []})
        slot["venue_markets"].append(ticker)
        slot["series"].add(_kalshi_series_of(m, series))
        open_s, close_s = _iso_ts(m.get("open_time")), _iso_ts(m.get("close_time"))
        if open_s is not None and close_s is not None:
            slot["windows"].append((open_s, close_s))
    return by_underlying


def _kalshi_series_of(market: dict, series: list) -> str:
    ticker = market.get("ticker") or ""
    known = {s.get("ticker") for s in series}
    for s in sorted(known, key=len, reverse=True):
        if s and ticker.startswith(s):
            return s
    return ticker.split("-")[0]


# -- Snapshot assembly -------------------------------------------------------

def build_snapshot(kalshi_series: list, kalshi_markets: list,
                   poly_markets: list, now_et: datetime,
                   exchange_status: dict | None = None,
                   resolved_indexes: dict | None = None) -> dict:
    """Assemble one universe snapshot. Empty venue input -> empty universe.

    resolved_indexes maps series ticker -> {"index", "origin", "basis"} as
    resolved by fetch_kalshi_universe from the venue's own fields; the
    recorder-verified table and then UNKNOWN remain the fallback chain.
    exchange_status is the venue's own GET /exchange/status payload, echoed
    for evidence; it is not a gate input (the per-series open window is).
    """
    resolved_indexes = resolved_indexes or {}
    kall = _series_to_universe(kalshi_series, kalshi_markets)
    poly: dict[str, dict] = {}
    for m in poly_markets:
        slug = str(m.get("slug"))
        parts = slug.lower().split("-")
        underlying = ""
        for i, p in enumerate(parts):
            if p in ("btc", "eth", "sol", "xrp"):
                underlying = p
                break
        if not underlying:
            continue
        slot = poly.setdefault(underlying.upper(),
                               {"asset_class": "CRYPTO", "venue_markets": [],
                                "series": {"POLY_US:" + underlying.upper()},
                                "windows": []})
        slot["venue_markets"].append(slug)
        open_s, close_s = _iso_ts(m.get("gameStartTime")), _iso_ts(m.get("endDate"))
        if open_s is None:
            open_s = _iso_ts(m.get("startDate"))
        if open_s is not None and close_s is not None:
            slot["windows"].append((open_s, close_s))

    # A series with no open market today stays visible as DORMANT (GOLD case).
    for s in kalshi_series:
        ticker = s.get("ticker")
        if not ticker or s.get("frequency") not in (None, "fifteen_min"):
            continue
        underlying, asset_class = parse_kalshi_series(ticker)
        if underlying not in kall:
            kall[underlying] = {"asset_class": asset_class, "venue_markets": [],
                                "series": {ticker}, "windows": []}

    entries = []
    for underlying in sorted(set(kall) | set(poly)):
        k_side = kall.get(underlying)
        p_side = poly.get(underlying)
        venues = []
        if k_side:
            venues.append("kalshi")
        if p_side:
            venues.append("polymarket_us")
        asset_class = (k_side or p_side)["asset_class"]
        live_k = bool(k_side and k_side["venue_markets"])
        live_p = bool(p_side and p_side["venue_markets"])
        cross = live_k and live_p and any(
            windows_overlap(a, b)
            for a in (k_side["windows"] or [(0.0, 0.0)])
            for b in (p_side["windows"] or [(0.0, 0.0)]))
        if not live_k and not live_p:
            state = "DORMANT"
        elif cross:
            state = "CROSS_VENUE"
        else:
            state = "SINGLE_VENUE"
        entry = {
            "underlying": underlying,
            "asset_class": asset_class,
            "state": state,
            "venues": venues,
            "session_open": session_open(
                asset_class, now_et,
                _venue_status_windows(k_side or p_side)),
            "markets": {},
            "settlement_index": {},
            "settlement_index_source": {},
        }
        if k_side:
            series_ticker = sorted(k_side["series"])[0] if k_side["series"] else ""
            entry["markets"]["kalshi"] = {
                "series": series_ticker,
                "market_tickers": sorted(set(k_side["venue_markets"])),
                "open_windows": len(k_side["windows"]),
            }
            info = resolved_indexes.get(series_ticker) or {}
            entry["settlement_index"]["kalshi"] = settlement_index_for(
                underlying, series_ticker, "kalshi",
                resolved=info.get("index"))
            entry["settlement_index_source"]["kalshi"] = {
                "origin": info.get("origin", ""),
                "basis": info.get("basis", "")}
        if p_side:
            entry["markets"]["polymarket_us"] = {
                "slugs": sorted(set(p_side["venue_markets"])),
                "open_windows": len(p_side["windows"]),
            }
            entry["settlement_index"]["polymarket_us"] = settlement_index_for(
                underlying, "", "polymarket_us")
        entries.append(entry)

    active = sorted({e["markets"]["kalshi"]["series"] for e in entries
                     if "kalshi" in e["markets"] and e["state"] != "DORMANT"})
    poly_only = sorted({"POLY_US:" + e["underlying"] for e in entries
                        if e["state"] != "DORMANT" and "polymarket_us" in e["markets"]
                        and "kalshi" not in e["markets"]})
    unknown_idx = sorted(
        "%s:%s" % (venue, m.get("series") or e["underlying"])
        for e in entries for venue, m in e["markets"].items()
        if e["settlement_index"].get(venue) == UNKNOWN)
    unresolved_detail = sorted(
        [{"series": ticker, "basis": r.get("basis", "")}
         for ticker, r in resolved_indexes.items()
         if r.get("index") == UNKNOWN], key=lambda d: d["series"])
    shard_status = {}
    if isinstance(exchange_status, dict):
        for shard in exchange_status.get("exchange_index_statuses") or []:
            if isinstance(shard, dict) and shard.get("exchange_index") is not None:
                shard_status[str(shard["exchange_index"])] = shard
    return {
        "schema": "universe.discovery/1",
        "generated_at_ts": time.time(),
        "generated_at_et": now_et.isoformat(),
        "counts": {
            "cross_venue": sum(1 for e in entries if e["state"] == "CROSS_VENUE"),
            "single_venue": sum(1 for e in entries if e["state"] == "SINGLE_VENUE"),
            "dormant": sum(1 for e in entries if e["state"] == "DORMANT"),
            "unknown_settlement_index": len(unknown_idx),
        },
        "universe": active + poly_only,
        "entries": entries,
        "dormant_series": sorted(
            e["markets"]["kalshi"]["series"] for e in entries
            if e["state"] == "DORMANT" and "kalshi" in e["markets"]),
        "unknown_settlement_index": unknown_idx,
        "unresolved_settlement_index": unresolved_detail,
        "exchange_status": exchange_status,
        "venue_shard_status": shard_status,
    }


def discover_once(out_path: Path = DEFAULT_OUT, now_et: datetime | None = None) -> dict:
    """One live discovery pass against both venues; writes the snapshot."""
    from kalshi_client import KalshiClient

    now_et = now_et or _et_now()
    client = KalshiClient()
    try:
        series, markets, resolved = fetch_kalshi_universe(client)
        poly = fetch_poly_us_markets()
        try:
            exchange_status = client._request("GET", "/exchange/status")
        except Exception as e:
            log.warning("exchange status failed: %s", type(e).__name__)
            exchange_status = None
    finally:
        client.close()
    snap = build_snapshot(series, markets, poly, now_et,
                          resolved_indexes=resolved,
                          exchange_status=exchange_status)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
    return snap


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Discovery-driven 15M universe service")
    ap.add_argument("--once", action="store_true", help="one pass then exit")
    ap.add_argument("--poll", type=int, default=POLL_SEC, help="seconds between passes")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="snapshot path")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    while True:
        snap = None
        try:
            snap = discover_once(args.out)
            c = snap["counts"]
            log.info("universe: cross=%d single=%d dormant=%d unknown_idx=%d -> %s",
                     c["cross_venue"], c["single_venue"], c["dormant"],
                     c["unknown_settlement_index"], args.out)
        except Exception:
            log.exception("discovery pass failed; previous snapshot left in place")
        if args.once:
            if snap is None:
                # nothing produced this pass: exit 1 with no stdout so the jobs
                # row alerts as a failed run, never as a "non-JSON" mystery
                return 1
            # One JSON object on stdout: scripts/scheduled_jobs.py run_job
            # parses stdout as JSON and alerts on anything else, so --once is
            # the job-callable form (the poll loop stays stdout-silent).
            print(json.dumps({"out": str(args.out), "counts": snap["counts"],
                              "universe_size": len(snap["universe"])}))
            return 0
        time.sleep(args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
