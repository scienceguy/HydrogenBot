"""GAP105-12 second-pass edge audit: redstone_feed.py seams the primary suites leave open.

Existing coverage mapped first by grepping the redstone test files:
test_redstone_feed.py, test_gap47_10_gap47_redstone_feed_parse.py,
test_gap63_18_gap63_redstone_feed.py, test_gap100_16_gap100_redstone_feed.py.

Checked and already pinned - NOT duplicated here:
- Missing timestamp defaults to now on BOTH the HTTP and WS ingest paths
  (gap47_10 test_missing_timestamp_defaults_to_now; the source uses
  _to_int(payload.get("timestamp"), now) in _ingest_http_payload and
  handle_ws_message, so there is no WS-only gap).
- resolve_key with a whitespace-only config value returns "" early (gap100_16
  test_resolve_key_whitespace_only_config_returns_empty).
- _to_int on int/str/int-float/None/bad-string/dict (gap63_18, gap47_10).
- fresh_price at 999/1001 ms past max_staleness_ms (gap63_18) - but not at ==.
- HttpThrottle clamp, first-free, exact reserve, and after-1000s zero (gap100_16)
  - but not the exactly-==min_interval zero-delay boundary.

Filled gaps in this file:
1. fresh_price at exactly max_staleness_ms: the > comparison accepts == and
   rejects ==+1 (the 999/1001 pair skips the boundary).
2. _to_int on int() semantics the suites skip: "5.7" (ValueError -> default),
   [] (TypeError -> default), "-5" (accepted -5: converter, not validator - the
   validator owns future-skew), " 7 " (int() tolerates surrounding whitespace).
3. load_endpoints/startup_gate with whitespace-only primary env values: .strip()
   treats them as unset; a fallback-only config is not a standalone feed (returns
   []), and startup_gate degrades naming both primary variables.
4. get_price alias: identical to get_fresh_price, incl. case-insensitive symbol
   lookup and read-time expiry on a frozen stream.
5. HttpThrottle at exactly min_interval: delay == 0.0 is not slept and _last
   advances to now, so the next acquire is charged min_interval again (the
   `delay > 0.0` boundary).

Strict-xfail production gaps (one function each; the suite stays green and
flips to a strict xpass if fixed):
G1 _to_float coerces JSON booleans: True -> 1.0, False -> 0.0. JSON booleans
   are not numbers; this is type coercion, not parsing.
G2 process_tick accepts non-finite prices (nan/inf/-inf), stores them and returns
   True, so fresh_price serves nan/inf instead of dropping the tick.
G3 process_tick raises ValueError/TypeError on non-numeric prices ("abc", "",
   None) instead of returning False, so an unguarded caller crashes; the HTTP/WS
   ingress guards through _to_float, the validator itself does not.

Pure/mocked fixtures: no network, no keys, no live services. DRY only.
ASCII only. No production edits.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO_ROOT))

import redstone_feed as rf  # noqa: E402


class _Clock:
    def __init__(self, t: int) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


def _validator(max_staleness_ms: int = 1000, max_future_skew_ms: int = 500,
               now: int = 1_000_000):
    clock = _Clock(now)
    v = rf.TickValidator(
        symbols=(),
        max_staleness_ms=max_staleness_ms,
        max_future_skew_ms=max_future_skew_ms,
        clock=clock,
        on_price_update=lambda *a: None,
    )
    return v, clock


# ---------- fresh_price at the exact staleness boundary ----------

def test_fresh_price_exact_max_staleness_boundary():
    v, clock = _validator(max_staleness_ms=1000)  # clock base 1_000_000
    assert v.process_tick("BTC", 100.0, 1_000_000) is True
    clock.t = 1_001_000  # age == max_staleness_ms
    assert v.fresh_price("BTC") == 100.0  # == is accepted (strict >)
    clock.t = 1_001_001  # age == max_staleness_ms + 1
    assert v.fresh_price("BTC") is None


# ---------- _to_int: int() semantics, not numeric-string coercion ----------

def test_to_int_int_semantics_not_numeric_strings():
    # int("5.7") raises ValueError, int([]) raises TypeError: both fall back.
    assert rf._to_int("5.7", -1) == -1
    assert rf._to_int([], -1) == -1
    # int("-5") is a valid integer: the converter accepts negatives; the
    # validator, not _to_int, owns future-skew rejection.
    assert rf._to_int("-5", -1) == -5
    # int() tolerates surrounding whitespace.
    assert rf._to_int(" 7 ", -1) == 7


# ---------- load_endpoints / startup_gate: whitespace-only primary values ----------

def test_load_endpoints_whitespace_only_primary_is_unset_and_fallback_is_not_standalone(
        tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "BW_PRIMARY_KEY_FILE",
                        tmp_path / "absent-primary.json")
    monkeypatch.setattr(rf, "BW_FALLBACK_KEY_FILE",
                        tmp_path / "absent-fallback.json")
    env = {
        rf.ENV_PRIMARY_GATEWAY_URL: "   ",
        rf.ENV_PRIMARY_API_KEY: "\t\n",
        rf.ENV_FALLBACK_GATEWAY_URL: "https://fallback.example",
        rf.ENV_FALLBACK_API_KEY: "fb-key",
    }
    # A fallback-only config is a misconfiguration, never a standalone feed.
    assert rf.load_endpoints(env) == []
    # With a real primary, a whitespace fallback is ignored, not fatal.
    env[rf.ENV_PRIMARY_GATEWAY_URL] = "https://primary.example"
    env[rf.ENV_PRIMARY_API_KEY] = "pk"
    env[rf.ENV_FALLBACK_GATEWAY_URL] = "  "
    env[rf.ENV_FALLBACK_API_KEY] = ""
    endpoints = rf.load_endpoints(env)
    assert len(endpoints) == 1
    assert endpoints[0].label == "primary"


def test_startup_gate_whitespace_only_primary_values_degrade_naming_both_vars():
    env = {
        rf.ENV_PRIMARY_GATEWAY_URL: "  ",
        rf.ENV_PRIMARY_API_KEY: "",
        rf.ENV_FALLBACK_GATEWAY_URL: "https://fallback.example",
        rf.ENV_FALLBACK_API_KEY: "fb-key",
    }
    plan = rf.startup_gate(require_auth=True, fail_fast=False, env=env)
    assert plan.mode == "degraded"
    assert plan.missing == (rf.ENV_PRIMARY_GATEWAY_URL, rf.ENV_PRIMARY_API_KEY)
    assert plan.fallback_anchor == "coinbase"
    assert rf.ENV_PRIMARY_GATEWAY_URL in plan.degrade_reason
    assert rf.ENV_PRIMARY_API_KEY in plan.degrade_reason
    with pytest.raises(rf.RedstoneConfigError) as excinfo:
        rf.startup_gate(require_auth=True, fail_fast=True, env=env)
    assert rf.ENV_PRIMARY_GATEWAY_URL in str(excinfo.value)
    assert rf.ENV_PRIMARY_API_KEY in str(excinfo.value)


# ---------- get_price alias ----------

def test_get_price_alias_matches_get_fresh_price_and_upper_cases_symbol():
    clock = _Clock(1_000_000)
    client = rf.RedstoneFeedClient(
        symbols=["BTC"], endpoints=[], max_staleness_ms=1000, clock=clock)
    assert client.process_tick("btc", 100.0, 1_000_000) is True
    assert client.get_price("BTC") == client.get_fresh_price("BTC") == 100.0
    assert client.get_price("btc") == 100.0  # alias upper-cases via fresh_price
    assert client.get_price("NOPE") is None
    clock.t = 1_001_001
    assert client.get_price("BTC") is None  # read-time expiry, not a frozen price


# ---------- HttpThrottle: exactly min_interval, zero delay, refresh ----------

def test_http_throttle_exact_min_interval_zero_delay_refreshes_last():
    now = [0.0]
    sleeps = []
    t = rf.HttpThrottle(clock=lambda: now[0], sleep=sleeps.append)
    assert t.acquire() == 0.0
    now[0] += rf.HTTP_MIN_INTERVAL_SEC  # elapsed == min_interval exactly
    assert t.acquire() == 0.0  # delay == 0.0 is not slept
    assert sleeps == []
    # _last advanced to now, so the next acquire is charged the full interval.
    assert t.acquire() == rf.HTTP_MIN_INTERVAL_SEC
    assert sleeps == [rf.HTTP_MIN_INTERVAL_SEC]


# ---------- strict xfail: production gaps ----------

@pytest.mark.xfail(strict=True,
                   reason="G1: _to_float coerces JSON booleans to 1.0/0.0 instead of rejecting them")
def test_to_float_rejects_json_booleans():
    assert rf._to_float(True) is None
    assert rf._to_float(False) is None


@pytest.mark.xfail(strict=True,
                   reason="G2: process_tick accepts non-finite prices (nan/inf) and serves them via fresh_price")
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")],
                         ids=["nan", "inf", "-inf"])
def test_process_tick_drops_non_finite_price(bad):
    v, clock = _validator()
    assert v.process_tick("BTC", bad, clock.t) is False
    assert v.fresh_price("BTC") is None


@pytest.mark.xfail(strict=True,
                   reason="G3: process_tick raises ValueError/TypeError on non-numeric prices instead of returning False")
@pytest.mark.parametrize("bad", ["abc", "", None], ids=["abc", "empty", "none"])
def test_process_tick_drops_non_numeric_price_instead_of_raising(bad):
    v, clock = _validator()
    assert v.process_tick("BTC", bad, clock.t) is False