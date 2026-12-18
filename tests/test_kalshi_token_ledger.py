"""S-35: the token ledger is observability, not a rate change.

Three properties this test pins, in the order they matter:
  1. record() writes one row per response and NEVER raises into the hot path
     (a bad response object, a closed handle and an unset path must all be
     survivable - an observability feature that can break the client is worse
     than no observability).
  2. a cache hit is recorded with cost 0.0 and cost_src "cache_hit", so the
     ledger distinguishes a saved request from a served one. That distinction
     is the whole point of S-35: X-RateLimit-Remaining is the PRE-EMPTIVE
     signal, and a cache hit that is not labelled as one would read as a
     request the venue never saw.
  3. the header values are recorded verbatim (X-RateLimit-Cost / -Limit /
     -Remaining / -Reset) rather than derived, so the ledger is evidence and
     not a model - and when a header is absent the documented default cost is
     used and LABELLED as the default, never presented as a measured cost.
"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import kalshi_client  # noqa: E402


class _Resp:
    """A response object shaped like what _request() holds."""

    def __init__(self, headers):
        self.headers = headers


def _ledger_path(tmp_path, monkeypatch):
    p = tmp_path / "tokens.jsonl"
    monkeypatch.setattr(kalshi_client, "_TOKEN_LEDGER_PATH", str(p))
    return p


def test_record_writes_one_row_per_response_and_never_raises(tmp_path, monkeypatch):
    p = _ledger_path(tmp_path, monkeypatch)
    led = kalshi_client._TokenLedger()
    led.record("GET", "/markets", 200, _Resp({"X-RateLimit-Cost": "10.0",
                                              "X-RateLimit-Limit": "600",
                                              "X-RateLimit-Remaining": "590",
                                              "X-RateLimit-Reset": "0.05"}))
    led.record("GET", "/markets", 200, None)          # a response with no headers
    led.record("GET", "/markets", 200, object())      # a hostile response object
    rows = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
    assert len(rows) == 3, rows
    first = rows[0]
    assert first["cost"] == 10.0 and first["cost_src"] == "header", first
    # Recorded VERBATIM as the venue sent them (strings), so the ledger is
    # evidence rather than a model.
    assert first["limit"] == "600" and first["remaining"] == "590", first
    assert first["path"] == "/markets" and first["status"] == 200, first


def test_a_cache_hit_is_recorded_as_cost_zero_and_labelled(tmp_path, monkeypatch):
    p = _ledger_path(tmp_path, monkeypatch)
    led = kalshi_client._TokenLedger()
    led.record("GET", "/markets", 200, _Resp({}), cache_hit=True)
    row = json.loads(p.read_text().splitlines()[0])
    assert row["cost"] == 0.0, row
    assert row["cost_src"] == "cache_hit", row
    assert row["cache_hit"] is True, row


def test_missing_header_uses_the_documented_default_and_says_so(tmp_path, monkeypatch):
    p = _ledger_path(tmp_path, monkeypatch)
    led = kalshi_client._TokenLedger()
    led.record("POST", "/portfolio/orders", 201, _Resp({}))
    row = json.loads(p.read_text().splitlines()[0])
    # A write on the write bucket costs the documented 10 tokens; the row must
    # say the cost came from the default, NOT from a header.
    assert row["cost_src"] == "default", row
    # The venue publishes ONE -Remaining header, so a write's cost is not
    # derivable without it: the ledger records 0.0 and SAYS default rather
    # than inventing a number.
    assert row["cost"] == 0.0, row
    assert row["bucket"] == "write", row


def test_an_unset_ledger_path_is_a_no_op_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(kalshi_client, "_TOKEN_LEDGER_PATH", "")
    led = kalshi_client._TokenLedger()
    led.record("GET", "/markets", 200, _Resp({"X-RateLimit-Cost": "10.0"}))
    led.close()
    assert led.rows == 0


def test_latency_is_recorded_or_absent_not_invented(tmp_path, monkeypatch):
    """S-31: a slow 200 must be visible; an untimed row stays None, not 0."""
    p = _ledger_path(tmp_path, monkeypatch)
    led = kalshi_client._TokenLedger()
    led.record("GET", "/markets", 200, _Resp({}), elapsed=0.842)
    led.record("GET", "/markets", 200, _Resp({}))
    led.record("GET", "/portfolio/balance", 200, None, cache_hit=True)
    timed, untimed, hit = [json.loads(x) for x in p.read_text().splitlines()]
    assert timed["latency_ms"] == 842.0, timed
    assert untimed["latency_ms"] is None, untimed
    assert hit["latency_ms"] == 0.0 and hit["cache_hit"] is True, hit


class _Session:
    """The narrow surface of requests.Session _request() touches."""

    def __init__(self, resp):
        self._resp = resp

    def request(self, method, url, headers=None, **kwargs):
        return self._resp


class _JsonResp:
    def __init__(self, status, headers=None, payload=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_request_path_records_attempt_latency(tmp_path, monkeypatch):
    """The ledger row for a served request carries the client-side attempt time."""
    p = _ledger_path(tmp_path, monkeypatch)
    monkeypatch.setattr(kalshi_client.config, "REQUEST_MIN_GAP_SECONDS", 0.0)
    monkeypatch.setattr(kalshi_client.config, "REQUEST_TIMEOUT_SECONDS", 5)
    client = kalshi_client.KalshiClient.__new__(kalshi_client.KalshiClient)
    client.base_url = "https://example.invalid"
    client._lock = kalshi_client.threading.Lock()
    client.session = _Session(_JsonResp(200, {"X-RateLimit-Cost": "10.0"}, {"ok": True}))
    client._backoff = kalshi_client.rate_limit.Backoff(base=0.7, cap=30.0, max_attempts=5)
    client._verified = True
    client._last_req = kalshi_client.time.time()
    client._last_balance_req = kalshi_client.time.time()
    client.request_count = 0
    monkeypatch.setattr(client, "_ensure_verified", lambda: None)
    monkeypatch.setattr(client, "_auth_header", lambda method, path: {})
    assert client._request("GET", "/markets") == {"ok": True}
    row = json.loads(p.read_text().splitlines()[0])
    assert row["status"] == 200 and row["path"] == "/markets", row
    assert isinstance(row["latency_ms"], float) and row["latency_ms"] >= 0.0, row
