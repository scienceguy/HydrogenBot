"""GAP59-03: contract tests for scripts/crossvenue_live.py.

DRY-only: the venue HTTP is monkeypatched at the module's own `get` (or
urllib.request.urlopen for the get() test) - no network, no keys, no venue
writes. Every fixture is an in-memory dict/list.

Contract under test:
  * get(): performs a GET with User-Agent xvenue/1.0 and timeout=20 and
    returns the parsed JSON body.
  * kalshi_mid(series, w15): reads the open market list for the series, uses
    *_dollars when numeric, falls back to legacy cents / 100, skips markets
    with a missing bid or ask, returns the first usable mid as a float,
    returns None when no market is usable, and returns an "ERR ..." string
    (never raises) when the fetch or the payload shape is wrong.
  * poly_mid(coin, w15): GETs the slug markets, requires a non-empty list,
    takes token 0 from clobTokenIds, requires both bids and asks on the book,
    returns (max bid + min ask) / 2, returns None when the payload is empty or
    a side is missing, and returns an "ERR ..." string (never raises).
  * main(): aligns the window to a 15m boundary, prints the header, one line
    per COINS entry in order, formats a signed 3-dp deviation, prints "n/a"
    when either side is not numeric, and survives per-coin errors.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "crossvenue_live.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import crossvenue_live as c  # noqa: E402


def _fake_get(mapping):
    """v.get replacement: url -> payload (or exception to raise). Records URLs."""
    calls = []

    def fake(url):
        calls.append(url)
        item = mapping.get(url)
        if isinstance(item, BaseException):
            raise item
        return item

    return fake, calls


# --- get() ------------------------------------------------------------------


def test_get_parses_json_and_sends_ua_and_timeout(monkeypatch):
    captured = {}

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["ua"] = req.get_header("User-agent")
        captured["timeout"] = timeout
        return FakeResp(b'{"ok": true}')

    monkeypatch.setattr(c.urllib.request, "urlopen", fake_urlopen)
    assert c.get("https://example.invalid/x") == {"ok": True}
    assert captured["url"] == "https://example.invalid/x"
    assert captured["ua"] == "xvenue/1.0"
    assert captured["timeout"] == 20


def test_get_propagates_url_errors(monkeypatch):
    def boom(req, timeout=None):
        raise OSError("no route")

    monkeypatch.setattr(c.urllib.request, "urlopen", boom)
    with pytest.raises(OSError):
        c.get("https://example.invalid/y")


# --- kalshi_mid -------------------------------------------------------------


def test_kalshi_mid_uses_dollars_fields(monkeypatch):
    fake, calls = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXBTC15M": {
            "markets": [
                {"yes_bid_dollars": "0.41", "yes_ask_dollars": 0.43},
            ]
        }
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.kalshi_mid("KXBTC15M", 1700000000) == pytest.approx(0.42)
    assert calls and "series_ticker=KXBTC15M" in calls[0]
    assert "status=open" in calls[0] and "limit=100" in calls[0]


def test_kalshi_mid_falls_back_to_legacy_cents(monkeypatch):
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXETH15M": {
            "markets": [
                {"yes_bid": 55, "yes_ask": 57},
            ]
        }
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.kalshi_mid("KXETH15M", 0) == pytest.approx(0.56)


def test_kalshi_mid_mixed_dollars_and_cents(monkeypatch):
    # bid in dollars, ask in legacy cents
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXSOL15M": {
            "markets": [{"yes_bid_dollars": 0.30, "yes_ask": 34}]
        }
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.kalshi_mid("KXSOL15M", 0) == pytest.approx(0.32)


def test_kalshi_mid_skips_unusable_markets_and_takes_next(monkeypatch):
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXDOGE15M": {
            "markets": [
                {"yes_bid_dollars": None, "yes_ask_dollars": None},   # skipped
                {"yes_bid": "", "yes_ask": ""},                      # skipped (empty str)
                {"yes_bid_dollars": 0.20, "yes_ask_dollars": 0.30},  # usable
            ]
        }
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.kalshi_mid("KXDOGE15M", 0) == pytest.approx(0.25)


def test_kalshi_mid_none_when_no_usable_market(monkeypatch):
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXBNB15M": {
            "markets": [{"yes_bid_dollars": None, "yes_ask_dollars": None}]
        }
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.kalshi_mid("KXBNB15M", 0) is None


def test_kalshi_mid_none_when_markets_absent_or_empty(monkeypatch):
    for payload in ({}, {"markets": []}):
        fake, _ = _fake_get({"https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXSOL15M": payload})
        monkeypatch.setattr(c, "get", fake)
        assert c.kalshi_mid("KXSOL15M", 0) is None


def test_kalshi_mid_err_when_markets_is_null(monkeypatch):
    # a null markets key is malformed payload: an ERR string, not a crash and
    # not a fabricated None
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXSOL15M": {"markets": None},
    })
    monkeypatch.setattr(c, "get", fake)
    out = c.kalshi_mid("KXSOL15M", 0)
    assert isinstance(out, str) and out.startswith("ERR ")


def test_kalshi_mid_returns_err_string_and_never_raises(monkeypatch):
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXBTC15M": OSError("boom"),
    })
    monkeypatch.setattr(c, "get", fake)
    out = c.kalshi_mid("KXBTC15M", 0)
    assert isinstance(out, str) and out.startswith("ERR ")


def test_kalshi_mid_err_on_non_dict_payload(monkeypatch):
    # a list body has no .get -> must be an ERR string, not a traceback
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXSOL15M": [1, 2, 3],
    })
    monkeypatch.setattr(c, "get", fake)
    out = c.kalshi_mid("KXSOL15M", 0)
    assert isinstance(out, str) and out.startswith("ERR ")


def test_kalshi_mid_ignores_non_numeric_bid_strings(monkeypatch):
    fake, _ = _fake_get({
        "https://external-api.kalshi.com/trade-api/v2/markets?status=open&limit=100&series_ticker=KXBTC15M": {
            "markets": [{"yes_bid_dollars": "abc", "yes_ask_dollars": 0.5}]
        }
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.kalshi_mid("KXBTC15M", 0) is None


# --- poly_mid ---------------------------------------------------------------


def _poly_book_url(token):
    return "https://clob.polymarket.com/book?token_id=" + token


def test_poly_mid_computes_mid_from_best_bid_and_ask(monkeypatch):
    markets_url = "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1700000000"
    book_url = _poly_book_url("token-abc")
    fake, calls = _fake_get({
        markets_url: [{"clobTokenIds": '["token-abc","token-def"]'}],
        book_url: {"bids": [{"price": "0.39"}, {"price": "0.41"}],
                   "asks": [{"price": "0.58"}, {"price": "0.60"}]},
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.poly_mid("btc", 1700000000) == pytest.approx(0.495)
    assert markets_url in calls and book_url in calls
    assert "btc-updown-15m-1700000000" in calls[0]


def test_poly_mid_uses_token_zero(monkeypatch):
    book_url = _poly_book_url("token-abc")
    fake, calls = _fake_get({
        "https://gamma-api.polymarket.com/markets?slug=eth-updown-15m-5": [{"clobTokenIds": '["token-abc","x"]'}],
        book_url: {"bids": [{"price": 0.5}], "asks": [{"price": 0.7}]},
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.poly_mid("eth", 5) == pytest.approx(0.6)
    assert book_url in calls


def test_poly_mid_none_when_markets_payload_not_a_list(monkeypatch):
    fake, _ = _fake_get({
        "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1": {"error": "no"},
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.poly_mid("btc", 1) is None


def test_poly_mid_none_when_markets_list_empty(monkeypatch):
    fake, _ = _fake_get({
        "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1": [],
    })
    monkeypatch.setattr(c, "get", fake)
    assert c.poly_mid("btc", 1) is None


def test_poly_mid_none_when_book_has_a_missing_side(monkeypatch):
    for book in ({"bids": [], "asks": [{"price": 0.5}]},
                 {"bids": [{"price": 0.5}], "asks": []},
                 {"bids": [], "asks": []}):
        fake, _ = _fake_get({
            "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1": [{"clobTokenIds": '["t"]'}],
            _poly_book_url("t"): book,
        })
        monkeypatch.setattr(c, "get", fake)
        assert c.poly_mid("btc", 1) is None


def test_poly_mid_returns_err_string_and_never_raises(monkeypatch):
    fake, _ = _fake_get({
        "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1": OSError("down"),
    })
    monkeypatch.setattr(c, "get", fake)
    out = c.poly_mid("btc", 1)
    assert isinstance(out, str) and out.startswith("ERR ")


def test_poly_mid_err_when_clob_token_ids_missing(monkeypatch):
    fake, _ = _fake_get({
        "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1": [{"no": "tokens"}],
    })
    monkeypatch.setattr(c, "get", fake)
    out = c.poly_mid("btc", 1)
    assert isinstance(out, str) and out.startswith("ERR ")


def test_poly_mid_none_when_book_payload_is_not_a_dict(monkeypatch):
    fake, _ = _fake_get({
        "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-1": [{"clobTokenIds": '["t"]'}],
        _poly_book_url("t"): [1, 2],
    })
    monkeypatch.setattr(c, "get", fake)
    # b.get on a list raises AttributeError -> ERR string, never a crash
    out = c.poly_mid("btc", 1)
    assert isinstance(out, str) and out.startswith("ERR ")


# --- main -------------------------------------------------------------------


def _run_main(monkeypatch, now, kalshi, poly):
    """Run main with fixed clock and per-coin mockers; return stdout."""
    seen = {}

    def fake_kalshi(series, w15):
        seen.setdefault("kalshi", []).append((series, w15))
        return kalshi.get(series)

    def fake_poly(coin, w15):
        seen.setdefault("poly", []).append((coin, w15))
        return poly.get(coin)

    monkeypatch.setattr(c, "kalshi_mid", fake_kalshi)
    monkeypatch.setattr(c, "poly_mid", fake_poly)
    monkeypatch.setattr(c.time, "time", lambda: now)
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        c.main()
    return buf.getvalue(), seen


def test_main_window_alignment_and_header(capsys, monkeypatch):
    now = 1_700_000_000
    w15 = now - now % 900
    out, seen = _run_main(monkeypatch, now,
                         {"KXBTC15M": 0.5, "KXETH15M": 0.5, "KXSOL15M": 0.5,
                          "KXDOGE15M": 0.5, "KXXRP15M": 0.5, "KXHYPE15M": 0.5,
                          "KXBNB15M": 0.5},
                         {"btc": 0.5, "eth": 0.5, "sol": 0.5, "doge": 0.5,
                          "xrp": 0.5, "hype": 0.5, "bnb": 0.5})
    assert out.splitlines()[0] == "15m window %d (%.0fs left)" % (w15, w15 + 900 - now)
    assert out.splitlines()[1].startswith("coin")
    assert seen["kalshi"][0] == ("KXBTC15M", w15)
    assert seen["poly"][0] == ("btc", w15)
    # all seven coins, in COINS order, each exactly once
    rows = [ln.split()[0] for ln in out.splitlines()[2:] if ln.strip()]
    assert rows == ["BTC", "ETH", "SOL", "DOGE", "XRP", "HYPE", "BNB"]
    assert all("0.000" in ln for ln in out.splitlines()[2:])


def test_main_signed_deviation_formatting(capsys, monkeypatch):
    out, _seen = _run_main(monkeypatch, 1_700_000_000,
                          {"KXBTC15M": 0.62, "KXETH15M": 0.50, "KXSOL15M": 0.50,
                           "KXDOGE15M": 0.50, "KXXRP15M": 0.50, "KXHYPE15M": 0.50,
                           "KXBNB15M": 0.50},
                          {"btc": 0.60, "eth": 0.50, "sol": 0.50, "doge": 0.50,
                           "xrp": 0.50, "hype": 0.50, "bnb": 0.50})
    btc_line = [ln for ln in out.splitlines() if ln.startswith("BTC")][0]
    assert "+0.020" in btc_line
    eth_line = [ln for ln in out.splitlines() if ln.startswith("ETH")][0]
    assert "0.000" in eth_line


def test_main_negative_deviation_has_minus_sign(capsys, monkeypatch):
    out, _seen = _run_main(monkeypatch, 1_700_000_000,
                          {"KXBTC15M": 0.55, "KXETH15M": 0.50, "KXSOL15M": 0.50,
                           "KXDOGE15M": 0.50, "KXXRP15M": 0.50, "KXHYPE15M": 0.50,
                           "KXBNB15M": 0.50},
                          {"btc": 0.60, "eth": 0.50, "sol": 0.50, "doge": 0.50,
                           "xrp": 0.50, "hype": 0.50, "bnb": 0.50})
    btc_line = [ln for ln in out.splitlines() if ln.startswith("BTC")][0]
    assert "-0.050" in btc_line


def test_main_prints_na_when_a_side_is_an_error_string(monkeypatch):
    out, _seen = _run_main(
        monkeypatch, 1_700_000_000,
        {"KXBTC15M": "ERR boom", "KXETH15M": 0.5, "KXSOL15M": 0.5,
         "KXDOGE15M": 0.5, "KXXRP15M": 0.5, "KXHYPE15M": 0.5, "KXBNB15M": 0.5},
        {"btc": 0.6, "eth": 0.5, "sol": 0.5, "doge": 0.5, "xrp": 0.5,
         "hype": 0.5, "bnb": 0.5},
    )
    btc_line = [ln for ln in out.splitlines() if ln.startswith("BTC")][0]
    assert "ERR boom" in btc_line
    assert "n/a" in btc_line
    # the other coins still render
    assert any(ln.startswith("ETH") and "0.000" in ln for ln in out.splitlines())


def test_main_survives_raising_venue_fetch(monkeypatch):
    # the real helpers swallow fetch errors into "ERR ..." strings, so main
    # must render n/a for every coin and never traceback
    def boom(url):
        raise OSError("venue down")

    monkeypatch.setattr(c, "get", boom)
    monkeypatch.setattr(c.time, "time", lambda: 1_700_000_000)
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        c.main()
    out = buf.getvalue()
    assert out.count("n/a") == 7
    assert "Traceback" not in out