"""GAP63-18: redstone_feed.py - mask_secret, TickState, FeedPlan and neighbors.

DRY-only, pure/mocked fixtures: no network, no keys, no live services. Target
scope: redstone_feed.py. Focus: the public symbols not yet referenced by tests
(mask_secret, TickState, FeedPlan), plus redact, TickValidator, load_endpoints,
_to_float/_to_int and _iter_price_items.

ASCII only. No production edits.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import redstone_feed as rf  # noqa: E402


# ---------- mask_secret ----------

def test_mask_secret_unset_variants():
    assert rf.mask_secret("") == "[unset]"
    assert rf.mask_secret("   ") == "[unset]"
    assert rf.mask_secret("\t\n") == "[unset]"


def test_mask_secret_redacts_entirely():
    secret = "sk-live-abcdef123456"
    masked = rf.mask_secret(secret)
    assert masked == rf._MASK
    assert secret not in masked
    assert masked != secret


# ---------- redact ----------

def test_redact_replaces_long_secret():
    text = "before SECRET123 after"
    assert rf.redact(text, ("SECRET123",)) == "before " + rf._MASK + " after"


def test_redact_leaves_short_secret_alone():
    # the guard is len(secret) >= 4: a 3-char secret is not replaced
    assert rf.redact("x abc y", ("abc",)) == "x abc y"


def test_redact_empty_secrets_and_absent():
    assert rf.redact("nothing to redact") == "nothing to redact"
    assert rf.redact("nothing to redact", ("", "ZZZZZZ")) == "nothing to redact"
    assert rf.redact("value with ZZZZZZ inside", ("ZZZZZZ",)) == "value with " + rf._MASK + " inside"


# ---------- TickState ----------

def test_tick_state_fields():
    ts = rf.TickState(price=101.5, timestamp_ms=1700000000000, received_at_ms=1700000000500)
    assert ts.price == 101.5
    assert ts.timestamp_ms == 1700000000000
    assert ts.received_at_ms == 1700000000500


# ---------- TickValidator ----------

class _Clock:
    def __init__(self, t=1_000_000):
        self.t = t

    def __call__(self):
        return self.t


def _validator(**kw):
    clock = kw.pop("clock", None) or _Clock()
    return rf.TickValidator(clock=clock, **kw), clock


def test_tick_validator_accepts_first_and_records():
    v, clock = _validator()
    assert v.process_tick("btc", 100.0, clock.t) is True
    assert "BTC" in v.latest_ticks
    assert v.fresh_price("BTC") == 100.0


def test_tick_validator_accepts_equal_timestamp():
    v, clock = _validator()
    assert v.process_tick("BTC", 1.0, clock.t) is True
    assert v.process_tick("BTC", 2.0, clock.t) is True  # equal ts is not "older"


def test_tick_validator_out_of_order_dropped_and_counted():
    v, clock = _validator()
    assert v.process_tick("BTC", 1.0, clock.t) is True
    assert v.process_tick("BTC", 2.0, clock.t + 100) is True
    assert v.process_tick("BTC", 999.0, clock.t + 50) is False  # older than latest
    assert v.out_of_order_drop_counts["BTC"] == 1
    assert v.fresh_price("BTC") == 2.0  # latest still wins


def test_tick_validator_stale_dropped_and_counted():
    # symbols= pre-seeds both per-symbol counter dicts to 0
    v, clock = _validator(symbols=("BTC",))
    assert v.process_tick("BTC", 1.0, clock.t) is True
    assert v.process_tick("BTC", 2.0, clock.t - 10_000) is False  # beyond TTL
    assert v.stale_drop_counts["BTC"] == 1
    assert v.future_skew_drop_counts["BTC"] == 0


def test_tick_validator_future_skew_dropped_and_counted():
    v, clock = _validator(symbols=("BTC",))
    assert v.process_tick("BTC", 1.0, clock.t) is True
    assert v.process_tick("BTC", 2.0, clock.t + 10_000) is False  # future beyond skew
    assert v.future_skew_drop_counts["BTC"] == 1
    assert v.stale_drop_counts["BTC"] == 0


def test_tick_validator_fresh_price_read_time_expiry():
    v, clock = _validator(max_staleness_ms=1000)
    assert v.process_tick("BTC", 100.0, clock.t) is True
    clock.t += 999
    assert v.fresh_price("BTC") == 100.0
    clock.t += 2  # now 1001 > 1000
    assert v.fresh_price("BTC") is None


def test_tick_validator_unknown_symbol_and_custom_clock():
    v, clock = _validator()
    assert v.fresh_price("NOPE") is None
    assert v.process_tick("ETH", 5.0, clock.t) is True  # on the frozen clock, not epoch 42
    assert v.fresh_price("ETH") == 5.0


def test_tick_validator_on_price_update_callback():
    calls = []
    v, clock = _validator(on_price_update=lambda *a: calls.append(a))
    assert v.process_tick("BTC", 100.0, clock.t) is True
    assert len(calls) == 1
    sym, price, ts, age = calls[0]
    assert (sym, price, ts) == ("BTC", 100.0, clock.t)
    assert age == 0


def test_tick_validator_default_counters_for_symbol_list():
    v, _ = _validator(symbols=("btc", "eth"))
    assert set(v.stale_drop_counts) == {"BTC", "ETH"}
    assert set(v.future_skew_drop_counts) == {"BTC", "ETH"}
    assert set(v.out_of_order_drop_counts) == {"BTC", "ETH"}


# ---------- FeedPlan ----------

def test_feed_plan_modes_and_properties():
    auth = rf.FeedPlan(mode="authenticated")
    assert auth.authenticated is True
    assert auth.degraded is False
    deg = rf.FeedPlan(mode="degraded", missing=("API_KEY",), degrade_reason="no key")
    assert deg.authenticated is False
    assert deg.degraded is True
    assert deg.missing == ("API_KEY",)
    assert deg.degrade_reason == "no key"
    off = rf.FeedPlan(mode="disabled")
    assert off.authenticated is False
    assert off.degraded is False


def test_feed_plan_defaults():
    p = rf.FeedPlan(mode="degraded")
    assert p.missing == ()
    assert p.endpoints == ()
    assert p.degrade_reason == ""
    assert p.fallback_anchor == ""


def test_feed_plan_endpoints_and_fallback_anchor():
    ep = rf.EndPoint(label="primary", gateway_url="https://p.example.com",
                    api_key="k", ws_url="wss://p.example.com/ws")
    p = rf.FeedPlan(mode="authenticated", endpoints=(ep,), fallback_anchor="coinbase")
    assert p.endpoints == (ep,)
    assert p.fallback_anchor == "coinbase"
    assert p.authenticated is True


# ---------- load_endpoints ----------

def test_load_endpoints_primary_only():
    eps = rf.load_endpoints({
        "REDSTONE_PRIMARY_GATEWAY_URL": "https://p.example.com/",
        "REDSTONE_PRIMARY_API_KEY": "k1",
        "REDSTONE_WS_URL": "wss://p.example.com/ws",
    })
    assert len(eps) == 1
    assert eps[0].label == "primary"
    assert eps[0].gateway_url == "https://p.example.com"  # trailing slash stripped
    assert eps[0].api_key == "k1"
    assert eps[0].ws_url == "wss://p.example.com/ws"


def test_load_endpoints_fallback_only_is_empty():
    # fallback-only is a mis-configuration, not a downgrade
    assert rf.load_endpoints({
        "REDSTONE_FALLBACK_GATEWAY_URL": "https://f.example.com",
        "REDSTONE_FALLBACK_API_KEY": "k2",
    }) == []


def test_load_endpoints_primary_and_fallback_ws_inherit():
    eps = rf.load_endpoints({
        "REDSTONE_PRIMARY_GATEWAY_URL": "https://p.example.com",
        "REDSTONE_PRIMARY_API_KEY": "k1",
        "REDSTONE_FALLBACK_GATEWAY_URL": "https://f.example.com",
        "REDSTONE_FALLBACK_API_KEY": "k2",
        "REDSTONE_WS_URL": "wss://p.example.com/ws",
    })
    assert [e.label for e in eps] == ["primary", "fallback"]
    assert eps[1].ws_url == "wss://p.example.com/ws"  # falls back to ENV_WS_URL


def test_load_endpoints_empty_when_nothing_configured():
    assert rf.load_endpoints({}) == []


# ---------- _to_float / _to_int / _iter_price_items ----------

def test_to_float_variants():
    assert rf._to_float("12.5") == 12.5
    assert rf._to_float(5) == 5.0
    assert rf._to_float("") is None
    assert rf._to_float("abc") is None
    assert rf._to_float(None) is None


def test_to_int_variants():
    assert rf._to_int("7", 3) == 7
    assert rf._to_int("x", 3) == 3  # falls back to default
    assert rf._to_int(None, 3) == 3


def test_iter_price_items_list_form():
    data = [{"symbol": "BTC", "price": 1.0}, {"symbol": "ETH", "price": 2.0}]
    out = dict(rf._iter_price_items(data))
    assert out == {"BTC": {"symbol": "BTC", "price": 1.0},
                   "ETH": {"symbol": "ETH", "price": 2.0}}


def test_iter_price_items_empty_for_none_and_dict():
    assert list(rf._iter_price_items(None)) == []
    assert list(rf._iter_price_items({})) == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))