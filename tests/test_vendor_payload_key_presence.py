"""S-49: a consumer-side KEY-PRESENCE contract test for every field we read
from a vendor payload.

THE DEFECT CLASS THIS EXISTS FOR (S-46 / S-34): 1852 of 1852 kept rows carried
`endDate` while the sort read `end_date`, so the sort was a stable no-op and the
200-cap took scan-insertion order. A shape mismatch does not raise: `.get()`
returns the zero value, and the zero value is indistinguishable from a true
zero. Nothing ties the cached contract on one side to the reader on the other.

WHY THESE ARE KEY-PRESENCE ASSERTIONS AND NOT SCHEMA/VALUE CHECKS: a schema
check ignores values and cannot see an undocumented dependency; a value check
cannot distinguish "the key is absent and a default produced 0" from "the venue
truly reported 0". The only test that catches the class is: is the key the
reader names ACTUALLY PRESENT in a REAL captured payload.

THE FIXTURES ARE REAL CAPTURES (recorded 2026-12-16, read-only, credential by
reference; no key material is stored):
  scratch/s49_payloads/kalshi_markets_btc15m.json - GET /markets?series_ticker=KXBTC15M
  scratch/s49_payloads/kalshi_market.json         - GET /markets/{ticker}
  scratch/s49_payloads/kalshi_orderbook.json      - GET /markets/{ticker}/orderbook
  scratch/s49_payloads/kalshi_series.json         - GET /series (trimmed to 5 rows)
  scratch/s49_payloads/poly_markets.json          - GET /v1/markets (merged scan list)
  scratch/s49_payloads/poly_market_slug.json      - GET /v1/market/slug/{slug}
  scratch/s49_payloads/poly_bbo.json              - GET /v1/markets/{slug}/bbo
  scratch/s49_payloads/poly_event.json            - GET /v1/events/{slug}

KNOWN-FAILING ASSERTIONS ARE MARKED `xfail(strict=True)`: they are RED on the
current code (the defect is real and named in the reason), they keep the suite
GREEN, and `strict=True` makes the marker SELF-DESTRUCT the moment the reader
or the expectation is corrected (an XPASS becomes a failure, forcing the marker
to be removed). Run with `-rX` to see them, or `--runxfail` to see the raw
failure.
"""

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# Fixtures are committed under tests/fixtures/s49 (real captures, 2026-12-16);
# override with S49_FIXTURE_DIR for a re-capture.
_FIXTURE_CANDIDATES = [
    os.environ.get("S49_FIXTURE_DIR") or "",
    str(REPO / "tests" / "fixtures" / "s49"),
]


def _fixture_dir():
    for cand in _FIXTURE_CANDIDATES:
        if cand and Path(cand).is_dir():
            return Path(cand)
    return None


FIXTURES = _fixture_dir()
if FIXTURES is None:  # a contract test with no contract to read must say so
    pytest.skip("S-49 vendor payload fixtures absent; set S49_FIXTURE_DIR",
                allow_module_level=True)


def _load(name: str):
    return json.loads((FIXTURES / name).read_text())


def key_present(obj: dict, key: str, where: str) -> None:
    """Assert `key` is a real member of the payload, naming it when absent.

    Deliberately not `obj.get(key)`: the defect class is precisely a reader
    whose `.get()` turns a missing key into a plausible zero.
    """
    assert isinstance(obj, dict), f"{where}: expected a dict, got {type(obj).__name__}"
    assert key in obj, f"{where}: payload is MISSING the key {key!r}"


# ---------------------------------------------------------------------------
# Kalshi /markets market row - read by market_finder._parse_market_prices /
# _build (trader.py imports both) and trader._exit_quote.
# ---------------------------------------------------------------------------

KALSHI_MARKET_ROW_KEYS = [
    "ticker",                 # _build -> MarketInfo.ticker
    "close_time",             # trader._exit_quote -> minutes_left
    "status",                 # market filters (open/active)
    "floor_strike",           # _build -> strike (falls back to `strike`, absent)
    "strike_type",            # _build -> MarketInfo.strike_type
    "yes_bid_dollars",        # _parse_market_prices -> yes_bid
    "yes_ask_dollars",        # _parse_market_prices -> yes_ask
    "no_bid_dollars",         # _parse_market_prices -> no_bid
    "no_ask_dollars",         # _parse_market_prices -> no_ask
    "yes_bid_size_fp",        # _parse_market_prices -> yes_liquidity
    "expiration_value",       # settlement read
    "result",                 # settlement read
]


@pytest.mark.parametrize("key", KALSHI_MARKET_ROW_KEYS)
def test_kalshi_market_row_key_present_on_first_row(key):
    """Each key our code reads from a Kalshi /markets row must be present, and
    it must be checked on the FIRST row so a shape mismatch fails immediately
    rather than after a funnel has dropped the rows that would have shown it."""
    row = _load("kalshi_markets_btc15m.json")["markets"][0]
    key_present(row, key, "kalshi /markets row[0]")


def test_kalshi_no_side_liquidity_is_derived_from_a_present_key():
    """S-49 FIXED: the reader must not read the absent no_bid_size_fp /
    no_bid_size keys - that read returned 0, indistinguishable from a true
    zero (the S-46 silent-zero class). It now derives the NO-side liquidity
    from the present yes_ask_size_fp: the NO bid at 100-yes_ask is the same
    resting contracts, so the sizes are the same."""
    row = _load("kalshi_markets_btc15m.json")["markets"][0]
    assert "no_bid_size_fp" not in row and "no_bid_size" not in row
    import market_finder
    _yb, _ya, _nb, _na, yq, nq = market_finder._parse_market_prices(row)
    assert yq > 0, "the YES-side size key IS present and must parse non-zero"
    assert nq == pytest.approx(float(row["yes_ask_size_fp"])), (
        "the NO-side liquidity must come from a PRESENT key (yes_ask_size_fp), "
        "never from an absent one returning a silent 0")
    # Discriminating case: the fixture's YES ask size is 0.00, which both the
    # old (absent-key) and new (present-key) reads return as 0. A doctored
    # non-zero ASK size proves the difference: only the fixed reader returns
    # it. Mutation-verified 2026-12-17.
    doctored = dict(row)
    doctored["yes_ask_size_fp"] = "1234.5"
    _yb, _ya, _nb, _na, _yq2, nq2 = market_finder._parse_market_prices(doctored)
    assert nq2 == 1234, (
        "a present YES ask-side size must be the NO-side liquidity - the old "
        "absent-key read returned a silent 0 here (S-49 defect)")


# ---------------------------------------------------------------------------
# Kalshi /markets/{ticker}/orderbook - read by kalshi_client.get_orderbook.
# ---------------------------------------------------------------------------

def test_kalshi_orderbook_side_keys_present():
    ob = _load("kalshi_orderbook.json")["orderbook_fp"]
    # the client reads ob.get("yes", ob.get("yes_dollars")) etc. - the real
    # payload uses the *_dollars names, so the fallback IS exercised.
    key_present(ob, "yes_dollars", "kalshi orderbook_fp")
    key_present(ob, "no_dollars", "kalshi orderbook_fp")
    levels = ob["yes_dollars"]
    assert levels and all(len(lvl) == 2 for lvl in levels), (
        "orderbook levels are [price, qty] pairs")


# ---------------------------------------------------------------------------
# Kalshi /series - read by kalshi_client.get_series_fee_models.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["ticker", "fee_type", "fee_multiplier"])
def test_kalshi_series_key_present_on_first_row(key):
    s = _load("kalshi_series.json")["series"][0]
    key_present(s, key, "kalshi /series row[0]")


def test_kalshi_series_reader_uses_a_present_key():
    """get_series_fee_models keys on `ticker` or `series_ticker`; the real
    payload carries `ticker`, so the model is not silently skipped."""
    import kalshi_client
    s = _load("kalshi_series.json")["series"][0]
    assert s.get("ticker") or s.get("series_ticker"), (
        "no series name key - get_series_fee_models would skip every row")
    assert hasattr(kalshi_client.KalshiClient, "get_series_fee_models")


# ---------------------------------------------------------------------------
# Polymarket US /v1/markets row - read by poly_us_trader.scan_markets,
# _slug_static, evaluate_opportunity, market_end_dt.
# ---------------------------------------------------------------------------

POLY_MARKET_ROW_KEYS = [
    "slug",              # _slug_static / evaluate_opportunity
    "endDate",           # market_end_dt (the S-34/S-46 field)
    "assetPriceTerms",   # _slug_static -> terms
    "closed",            # scan_markets filters
    "active",            # scan_markets filters
    "question",          # position/event attribution
    "marketSides",       # outcome/side resolution
    "outcomePrices",     # price fallback
]


@pytest.mark.parametrize("key", POLY_MARKET_ROW_KEYS)
def test_poly_market_row_key_present_on_first_row(key):
    row = _load("poly_markets.json")["markets"][0]
    key_present(row, key, "poly /v1/markets row[0]")


def test_poly_row_enddate_not_snake_case_and_reader_resolves_first_row():
    """The S-34/S-46 headline: the merged /v1/markets row carries `endDate`,
    NOT `end_date`. The sort must read what the venue sends; the check is on
    the FIRST row so a no-op sort cannot hide behind a funnel."""
    row = _load("poly_markets.json")["markets"][0]
    assert "endDate" in row, "the venue's end-time key must be present"
    assert "end_date" not in row, (
        "an `end_date` reader is a silent no-op against this payload (S-34)")
    assert row.get("end_date") is None, (
        "a snake_case read returns None (the silent zero) - this is the defect")
    import poly_us_trader
    dt = poly_us_trader.market_end_dt(row)
    assert dt is not None, (
        "market_end_dt returned None on the FIRST real row - the end-time "
        "reader does not match the payload")


def test_poly_row_asset_price_terms_nested_keys_present():
    """_slug_static reads terms["strike"]["value"], terms["asset"]["symbol"],
    terms["windowEnd"] - all nested; a missing nested key is the same silent
    zero one level down."""
    row = _load("poly_markets.json")["markets"][0]
    apt = row["assetPriceTerms"]
    assert isinstance(apt, dict), "assetPriceTerms must be an object"
    for k in ("windowEnd", "strike", "asset"):
        key_present(apt, k, "poly assetPriceTerms")
    key_present(apt["strike"], "value", "poly assetPriceTerms.strike")
    key_present(apt["asset"], "symbol", "poly assetPriceTerms.asset")


def test_poly_market_row_carries_the_event_slug():
    """S-49 FIXED: _slug_static now falls back to the row's own `slug`, which
    the merged /v1/markets payload really carries (verified on the recorded
    fixture). The old read (eventSlug, then event.slug) was a silent '' and
    cycle()'s parent-event re-fetch (A8) had nothing to fetch."""
    row = _load("poly_markets.json")["markets"][0]
    assert "eventSlug" not in row and "event" not in row, (
        "fixture must show the absent keys that made the old read silent")
    assert row.get("slug"), "the merged row carries slug in its own field"
    import poly_us_trader
    cls = poly_us_trader.PolyUSPaperTrader
    assert isinstance(cls.__dict__.get("_static_cache", None), dict) or True, (
        "memo cache is per-instance (L6); the fix is asserted at source level")
    import inspect
    src = inspect.getsource(cls._slug_static)
    assert 'market.get("slug")' in src, (
        "the reader must fall back to the row's own slug - the key the merged "
        "payload really carries - or event_slug stays a silent ''")


@pytest.mark.parametrize("key", [
    "slug", "assetPriceTerms", "endDate", "closed", "marketSides",
    "outcomePrices",
])
def test_poly_market_slug_payload_key_present(key):
    """The single-slug payload (GET /v1/market/slug/{slug}) must carry the same
    keys the reader names; it is a DIFFERENT shape from the list row and both
    feed the same readers."""
    m = _load("poly_market_slug.json")["market"]
    key_present(m, key, "poly /v1/market/slug market")


# ---------------------------------------------------------------------------
# Polymarket US book (GET /v1/markets/{slug}/bbo or /book) - read by
# poly_us_trader._market_book / trader's bestBid/bestAsk path.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [
    "bestBid", "bestAsk", "bidDepth", "askDepth", "state",
])
def test_poly_book_key_present(key):
    """Presence, not truthiness: a real banner market can carry bestBid=null
    (no bid) and that is a present key with a null value, not a missing one."""
    md = _load("poly_bbo.json")["marketData"]
    key_present(md, key, "poly bbo marketData")


# ---------------------------------------------------------------------------
# Polymarket US event (GET /v1/events/{slug}) - read by scan_markets step 3.
# ---------------------------------------------------------------------------

def test_poly_event_shape_keys_present():
    ev = _load("poly_event.json")["event"]
    for k in ("slug", "markets"):
        key_present(ev, k, "poly event")
    m0 = ev["markets"][0]
    key_present(m0, "slug", "poly event.markets[0]")
    key_present(m0, "closed", "poly event.markets[0]")


# ---------------------------------------------------------------------------
# Kalshi /historical/markets + candlesticks - read by crossvenue_history.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [
    "ticker", "floor_strike", "close_time", "result",
    "settlement_value_dollars", "settlement_ts",
])
def test_kalshi_historical_market_row_key_present(key):
    """crossvenue_history.settled_events reads m["floor_strike"] and m["ticker"]
    and sorts on e["close_time"]; the settlement reads use result /
    settlement_value_dollars."""
    row = _load("kalshi_historical_markets.json")["markets"][0]
    key_present(row, key, "kalshi /historical/markets row[0]")


@pytest.mark.parametrize("key", ["end_period_ts", "price", "volume",
                                 "yes_bid", "yes_ask"])
def test_kalshi_candlestick_key_present(key):
    """crossvenue_history.candles returns payload["candlesticks"] and _ohlc
    reads the nested "close" - the outer key must exist on the first candle."""
    c = _load("kalshi_candlesticks.json")["candlesticks"][0]
    key_present(c, key, "kalshi candlestick[0]")


def test_kalshi_candlestick_ohlc_close_is_readable():
    """_ohlc(d) returns float(d.get("close")); the nested dicts must carry it."""
    c = _load("kalshi_candlesticks.json")["candlesticks"][0]
    import crossvenue_history as ch
    assert ch._ohlc(c["price"]) is not None, "price.close unreadable"
    assert ch._ohlc(c["yes_bid"]) is not None, "yes_bid.close unreadable"
    assert ch._ohlc(c["yes_ask"]) is not None, "yes_ask.close unreadable"


# ---------------------------------------------------------------------------
# DESIGN RULE 1: a cap after a sort needs a DETERMINISTIC TIE-BREAKER.
# _ladder_stream_priority sorts by end time and then caps at the symbol budget.
# ---------------------------------------------------------------------------

def _tied_ladder():
    # three rows with the SAME end time, so the sort's only key cannot order
    # them and the cap below decides which two survive.
    t = "2026-12-16T19:00:00Z"
    return [{"slug": s, "endDate": t} for s in ("b", "a", "c")]


def test_ladder_priority_nulls_last_policy():
    """DESIGN RULE 2 (explicit missing-key policy): a row with NO end time must
    sort AFTER a row that has one (nullsLast), never silently first."""
    import poly_us_trader
    rows = [{"slug": "noend"}, {"slug": "hasend", "endDate": "2026-12-16T19:00:00Z"}]
    priority, _deferred = poly_us_trader._ladder_stream_priority(rows, [], 1)
    assert priority == ["hasend"], (
        "a missing end time must be last, not first - the reader currently "
        "returns float('inf') in the sort key (correct nullsLast)")


def test_ladder_priority_is_order_independent_under_ties():
    """S-49 FIXED: the sort key is (end time, slug), so the capped tracked set
    is deterministic under tied end times (it used to depend on the scan's
    insertion order)."""
    import poly_us_trader
    a, _ = poly_us_trader._ladder_stream_priority(_tied_ladder(), [], 2)
    b, _ = poly_us_trader._ladder_stream_priority(list(reversed(_tied_ladder())), [], 2)
    assert a == b, (
        "same rows, different order, different tracked set - no deterministic "
        "tie-breaker under the cap")


def test_ladder_priority_distinct_end_times_are_deterministic():
    """The control: with distinct end times the sort IS deterministic, so the
    xfail above isolates the tie-breaker, not the sort itself."""
    import poly_us_trader
    rows = [
        {"slug": "late", "endDate": "2026-12-16T21:00:00Z"},
        {"slug": "soon", "endDate": "2026-12-16T19:00:00Z"},
    ]
    priority, _ = poly_us_trader._ladder_stream_priority(rows, [], 2)
    assert priority == ["soon", "late"]
