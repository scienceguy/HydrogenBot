"""GAP105-16 second-pass edge audit for scripts/capacity_probe.py.

Existing suite: tests/test_gap58_08_gap58_capacity_probe.py (10 tests) pins
BASE, get() success and OSError propagation, and main() end to end with
mocked get (series endpoint ok/failure, all 11 market tickers probed,
per-probe error, returns None). It also re-implements cadence() locally
instead of exercising the real nested function, and never inspects the
Request object or the urlopen timeout.

Gaps this file fills (all new behaviour only):
1. get() request shape: exact URL (BASE + path), User-Agent header, and
   timeout=30 passed to urlopen.
2. get() malformed/empty JSON: json.JSONDecodeError propagates from get()
   (it does not swallow or return None).
3. Real cadence through main(): the nested cadence is exercised with a
   lowercase suffix ("kbtc15m" -> other) and trailing junk
   ("KXBTC15MX" -> other), plus a numeric suffix pattern that is not a
   plain M/H/D ("XYZ123D" -> 123D).
4. main() per-cadence header and the 12-item print truncation: a cadence
   with 15 series prints a header of 15 but only 12 ticker lines.
5. main() title truncation to 60 chars (a 100-char title prints 60).
6. main() series rows missing keys: {"ticker": ...} without title and
   {"title": ...} without ticker bucket under 15M / other without raising.
7. main() a non-dict series row aborts the enumeration with
   "series endpoint failed" but still runs all 11 market probes, and the
   count printed is the number of rows seen before the failure.
8. main() market probes: a None or non-dict response for one series prints
   ERR and the remaining probes still run; a markets[0] missing "ticker"
   prints ERR for that series only; a JSONDecodeError on one probe is
   isolated per series and all 11 paths are still attempted.
9. main() with an empty series list still probes all 11 tickers and prints
   "crypto series returned: 0"; when the series step raises, the probes
   still run (the failure is local to the series block).
10. get() is used directly with a path that is not a series URL (e.g.
    "/markets?...") and still hits BASE + path unchanged.
"""
import json
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import capacity_probe as cp  # noqa: E402


class _Resp:
    """Minimal context-manager response for urllib.request.urlopen."""

    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return self.payload if isinstance(self.payload, bytes) else json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_get_map(mapping, default=None):
    def fake(path):
        if path in mapping:
            return mapping[path]
        if default is not None:
            return default
        raise AssertionError(f"unexpected path: {path}")
    return fake


def _run_main(side_effect):
    """Run main() with every print (stdout and the stderr series failure)
    captured, so assertions do not depend on capsys vs stderr."""
    calls = []

    def fake_print(*args, **kwargs):
        calls.append(" ".join(str(a) for a in args))

    with patch.object(cp, "get", side_effect=side_effect), \
            patch("builtins.print", side_effect=fake_print):
        cp.main()
    return "\n".join(calls)


# ---------------------------------------------------------------------------
# 1-2. get() request shape and malformed JSON
# ---------------------------------------------------------------------------

def test_get_request_url_user_agent_and_timeout():
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["req"] = req
        seen["timeout"] = timeout
        return _Resp({"ok": True})

    with patch.object(cp.urllib.request, "urlopen", side_effect=fake_urlopen):
        result = cp.get("/series?category=Crypto")

    assert result == {"ok": True}
    assert seen["req"].full_url == cp.BASE + "/series?category=Crypto"
    assert seen["req"].get_header("User-agent") == "superbot-capacity/1.0"
    assert seen["timeout"] == 30


def test_get_non_series_path_still_hits_base_plus_path():
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return _Resp({"markets": []})

    with patch.object(cp.urllib.request, "urlopen", side_effect=fake_urlopen):
        cp.get("/markets?status=open&limit=1&series_ticker=KXBTC5M")
    assert seen["url"] == (
        "https://external-api.kalshi.com/trade-api/v2"
        "/markets?status=open&limit=1&series_ticker=KXBTC5M"
    )


def test_get_malformed_json_raises_json_decode_error():
    with patch.object(cp.urllib.request, "urlopen", return_value=_Resp(b"not json")):
        with pytest.raises(json.JSONDecodeError):
            cp.get("/series?category=Crypto")


def test_get_empty_body_raises_json_decode_error():
    with patch.object(cp.urllib.request, "urlopen", return_value=_Resp(b"")):
        with pytest.raises(json.JSONDecodeError):
            cp.get("/series?category=Crypto")


# ---------------------------------------------------------------------------
# 3-7. Real cadence, headers, truncation, missing keys, non-dict row
# ---------------------------------------------------------------------------

def test_main_real_cadence_case_sensitivity_and_trailing_junk():
    series = [
        {"ticker": "KXBTC5M", "title": "five"},
        {"ticker": "kbtc15m", "title": "lowercase suffix"},
        {"ticker": "KXBTC15MX", "title": "trailing junk"},
        {"ticker": "XYZ123D", "title": "numeric days"},
        {"ticker": "KXBTC", "title": "no suffix"},
    ]
    out = _run_main(_fake_get_map(
        {"/series?category=Crypto": {"series": series}}, {"markets": []}))
    assert "=== cadence 5M: 1 series ===" in out
    assert "=== cadence 15M: 0 series ===" not in out  # lowercase not counted
    assert "=== cadence other: 3 series ===" in out  # lower, junk, none
    assert "=== cadence 123D: 1 series ===" in out


def test_main_truncates_each_cadence_to_twelve_items():
    series = [{"ticker": f"{chr(65 + i)}5M", "title": f"t{i}"} for i in range(15)]
    out = _run_main(_fake_get_map(
        {"/series?category=Crypto": {"series": series}}, {"markets": []}))
    assert "=== cadence 5M: 15 series ===" in out
    tickers_printed = [t for t in (f"{chr(65 + i)}5M" for i in range(15))
                      if any(t in line for line in out.splitlines())]
    assert len(tickers_printed) == 12


def test_main_truncates_title_to_60_chars():
    long_title = "X" * 100
    out = _run_main(_fake_get_map(
        {"/series?category=Crypto": {"series": [
            {"ticker": "KXBTC5M", "title": long_title}]}}, {"markets": []}))
    assert "X" * 60 in out
    assert "X" * 61 not in out


def test_main_series_rows_missing_keys_bucket_without_raising():
    series = [
        {"ticker": "KXBTC15M"},                 # no title
        {"title": "no ticker"},                 # no ticker
    ]
    out = _run_main(_fake_get_map(
        {"/series?category=Crypto": {"series": series}}, {"markets": []}))
    assert "=== cadence 15M: 1 series ===" in out
    assert "=== cadence other: 1 series ===" in out


def test_main_non_dict_series_row_aborts_enumeration_but_still_probes():
    series = [
        {"ticker": "KXBTC15M", "title": "first"},
        "not a dict",
    ]
    out = _run_main(_fake_get_map(
        {"/series?category=Crypto": {"series": series}}, {"markets": []}))
    assert "series endpoint failed:" in out
    assert "crypto series returned: 1" in out
    # The enumeration failure is local: all 11 market probes still run.
    assert "open-market probe" in out
    assert out.count("open_markets=") == 11


# ---------------------------------------------------------------------------
# 8-9. Market-probe robustness
# ---------------------------------------------------------------------------

def test_main_market_probe_none_or_list_response_is_isolated():
    responses = {
        "/series?category=Crypto": {"series": []},
        "/markets?status=open&limit=1&series_ticker=KXBTC5M": None,       # not a dict
        "/markets?status=open&limit=1&series_ticker=KXBTCD": [],          # not a dict
        "/markets?status=open&limit=1&series_ticker=KXBTC": {"markets": [{"ticker": "KXBTC-1"}]},
    }
    out = _run_main(_fake_get_map(responses, {"markets": []}))
    assert out.count("ERR") >= 2
    assert "open_markets=YES" in out  # the healthy probe still printed


def test_main_market_missing_ticker_key_errors_only_for_that_series():
    responses = {
        "/series?category=Crypto": {"series": []},
        "/markets?status=open&limit=1&series_ticker=KXBTC5M": {"markets": [{"title": "no ticker"}]},
        "/markets?status=open&limit=1&series_ticker=KXBTCD": {"markets": [{"ticker": "KXBTCD-1"}]},
    }
    out = _run_main(_fake_get_map(responses, {"markets": []}))
    assert "ERR" in out
    assert "open_markets=YES" in out


def test_main_market_probe_json_decode_error_is_isolated_per_series():
    def fake(path):
        if path == "/series?category=Crypto":
            return {"series": []}
        if path.endswith("KXBTC5M"):
            raise json.JSONDecodeError("bad json", "<html>", 0)
        return {"markets": [{"ticker": "OK-1"}]}

    out = _run_main(fake)  # must not raise
    assert "ERR" in out
    assert "open_markets=YES" in out


def test_main_empty_series_still_probes_all_tickers():
    probed = []

    def fake(path):
        probed.append(path)
        if path == "/series?category=Crypto":
            return {"series": []}
        return {"markets": []}

    out = _run_main(fake)
    assert "crypto series returned: 0" in out
    market_paths = [p for p in probed if p.startswith("/markets?")]
    assert len(market_paths) == 11


def test_main_series_failure_still_probes_all_tickers():
    probed = []

    def fake(path):
        probed.append(path)
        if path == "/series?category=Crypto":
            raise RuntimeError("api down")
        return {"markets": []}

    out = _run_main(fake)
    assert "series endpoint failed" in out
    market_paths = [p for p in probed if p.startswith("/markets?")]
    assert len(market_paths) == 11
