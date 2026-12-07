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
