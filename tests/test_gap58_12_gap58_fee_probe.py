#!/usr/bin/env python3
"""Tests for scripts/fee_probe.py - venue taker fee vs model probe.

Covers the pure helpers (no network) and main() with a mocked venue client
(no live keys/services):

_find_fees:
- collects (path, float) for every key containing "fee" (case-insensitive) with
  an int/float value, recursing dicts and lists ([i] in path)
- numeric-string fee values are NOT collected (recursed into, no numeric found)
- a "fee" key whose value is a dict is recursed into; the inner keys are not
  fee-ish unless they themselves contain "fee"
- no fee keys -> []
- SUBSTRING matching: "notfee" matches "fee" as a substring (observed quirk,
  pinned here as current behavior; a word-boundary match would be preferable)

_implied_theta:
- fee / (contracts * price * (1-price)) when denom > 0
- zero fee with valid denom -> 0.0 (not None)
- None when denom <= 0: price 0.0 or 1.0, negative/zero contracts, negative price

main(slug) with mocked client:
- fee present -> exit 0, prints venue fee + implied Theta + diff, no NOTE
- preview raises -> exit 2, prints "preview failed" + the no-network NOTE
- no fee field in response -> venue/implied None, exit 0, "diff=n/a"
- custom slug is forwarded as marketSlug; non-dict response treated as no fee

DRY only - mocked client, tmp-free, no live network/keys/services.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/fee_probe.py")
_spec = importlib.util.spec_from_file_location("fee_probe", TOOL_PATH)
fp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fp)


# ---------------------------------------------------------------------------
# _find_fees
# ---------------------------------------------------------------------------

def test_find_fees_simple_top_level():
    assert fp._find_fees({"fee": 0.5}) == [(".fee", 0.5)]


def test_find_fees_nested_dict_and_list_paths():
    assert fp._find_fees({"a": {"takerFee": 0.25}, "b": [{"fee": 0.1}]}) == [
        (".a.takerFee", 0.25),
        (".b[0].fee", 0.1),
    ]


def test_find_fees_converts_int_to_float():
    assert fp._find_fees({"fee": 1}) == [(".fee", 1.0)]


def test_find_fees_ignores_non_numeric_fee_string():
    # "fee" key with a string value: recursed into, no numeric collected
    assert fp._find_fees({"fee": "0.5"}) == []


def test_find_fees_fee_key_with_dict_value_recurses():
    # dict under a fee key is recursed; inner key "inner" has no "fee"
    assert fp._find_fees({"fee": {"inner": 0.7}}) == []


def test_find_fees_no_fee_keys_empty():
    assert fp._find_fees({"price": 0.5, "qty": 10}) == []


def test_find_fees_substring_matches_notfee_observed_quirk():
    # "notfee" contains "fee" as a substring -> currently collected (observed)
    assert fp._find_fees({"notfee": 2.0, "fee_rate": 0.3}) == [
        (".notfee", 2.0),
        (".fee_rate", 0.3),
    ]


# ---------------------------------------------------------------------------
# _implied_theta
# ---------------------------------------------------------------------------

def test_implied_theta_typical():
    # 0.1 / (100 * 0.5 * 0.5) = 0.1/25 = 0.004
    assert fp._implied_theta(0.1, 100, 0.5) == pytest.approx(0.004)


def test_implied_theta_zero_fee_is_zero_not_none():
    assert fp._implied_theta(0, 100, 0.5) == 0.0


def test_implied_theta_known_value():
    # 2.375 / (100 * 0.25 * 0.75) = 2.375/18.75
    assert fp._implied_theta(2.375, 100, 0.25) == pytest.approx(0.12666666666666668)


@pytest.mark.parametrize("price", [0.0, 1.0])
def test_implied_theta_boundary_price_none(price):
    assert fp._implied_theta(1, 100, price) is None


@pytest.mark.parametrize("contracts", [0, -100])
def test_implied_theta_bad_contracts_none(contracts):
    assert fp._implied_theta(1, contracts, 0.5) is None


def test_implied_theta_negative_price_none():
    assert fp._implied_theta(1, 100, -0.5) is None


# ---------------------------------------------------------------------------
# main(slug) with a mocked venue client
# ---------------------------------------------------------------------------

class _FakeOrders:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def preview(self, payload):
        self.calls.append(payload)
        return self.responder(payload)


class _FakeClient:
    def __init__(self, responder):
        self.orders = _FakeOrders(responder)


def _patch_main(monkeypatch, responder, model_fee=0.4):
    """Patch the script's network/config surfaces; return the fake client."""
    client = _FakeClient(responder)
    monkeypatch.setattr(fp.poly, "_get_authenticated_client", lambda: client)
    monkeypatch.setattr(fp.poly, "_poly_price", lambda side, price: price)
    monkeypatch.setattr(fp.poly, "_poly_amount", lambda x: x)
    monkeypatch.setattr(fp, "_taker_fee", lambda qty, price: model_fee)
    monkeypatch.setattr(fp.config, "PM_FEE_MODEL", "us_tier")
    monkeypatch.setattr(fp.config, "PM_TAKER_COEFFICIENT", 0.095)
    return client


def test_main_with_fee_exit_0_and_values(monkeypatch, capsys):
    client = _patch_main(monkeypatch, lambda payload: {"fee": 0.5}, model_fee=0.5)
    rc = fp.main("btc-15m")
    out = capsys.readouterr().out
    assert rc == 0
    # three samples, each with venue=0.5 and diff = 0.5 - 0.5 = 0.0 (exact in float)
    assert out.count("venue=0.5") == 3
    assert out.count("diff=0.0") == 3
    assert "implied_Theta=None" not in out
    assert "NOTE: no network" not in out
    # request carries the slug and the taker (non-auction) intent
    assert client.orders.calls[0]["request"]["marketSlug"] == "btc-15m"
    assert client.orders.calls[0]["request"]["participateDontInitiate"] is False


def test_main_preview_exception_exit_2(monkeypatch, capsys):
    def boom(payload):
        raise RuntimeError("network down")

    _patch_main(monkeypatch, boom)
    rc = fp.main("btc-15m")
    out = capsys.readouterr().out
    assert rc == 2
    assert out.count("preview failed") == 3
    assert "NOTE: no network/preview data" in out
    assert "Tier 1 Theta=0.095 stays the conservative default" in out


def test_main_no_fee_field_exit_0(monkeypatch, capsys):
    _patch_main(monkeypatch, lambda payload: {"data": {"ok": True}})
    rc = fp.main("btc-15m")
    out = capsys.readouterr().out
    assert rc == 0
    assert out.count("no fee field in response keys") == 3
    assert out.count("implied_Theta=None") == 3
    assert out.count("diff=n/a") == 3


def test_main_custom_slug_forwarded(monkeypatch, capsys):
    client = _patch_main(monkeypatch, lambda payload: {"fee": 0.5})
    fp.main("my-custom-market")
    capsys.readouterr()
    assert client.orders.calls[0]["request"]["marketSlug"] == "my-custom-market"


def test_main_non_dict_response_treated_as_no_fee(monkeypatch, capsys):
    # preview returns a list -> _find_fees yields [] -> venue None, exit 0
    _patch_main(monkeypatch, lambda payload: [1, 2, 3])
    rc = fp.main("btc-15m")
    out = capsys.readouterr().out
    assert rc == 0
    assert out.count("no fee field in response keys") == 3