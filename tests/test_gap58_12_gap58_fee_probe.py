"""DRY-only unit tests for scripts/fee_probe.py (GAP58-12).

Focus: the pure helpers _find_fees and _implied_theta, and main()'s end-to-end
reporting under a mocked venue client (no network, no keys, no production
edits). The real client factory is replaced with a fake whose orders.preview
returns canned payloads, so every branch is exercised: fee found, fee absent,
preview raising.

Fixtures: stdout via capsys; the only mutable state is monkeypatched module
attributes (restored by pytest). The probe's real network path is never taken.

Pinned current behaviors (reported, not fixed): a string-valued fee is ignored
(_find_fees only accepts int/float); a boolean named "fee" is read as 1.0
(bool is an int subclass); and a preview that succeeds but carries no fee
field still exits 0, because rc is only set to 2 on an exception.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL_PATH = ROOT / "scripts" / "fee_probe.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("fee_probe_gap58_12", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    # the probe's module-level imports (config, polymarket_us_client,
    # poly_us_trader) resolve against the repo root; make that explicit
    sys.path.insert(0, str(ROOT))
    spec.loader.exec_module(mod)
    return mod


TOOL = _load_tool()


class _FakeOrders:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def preview(self, payload):
        self.calls.append(payload)
        if self.exc is not None:
            raise self.exc
        return self.response


class _FakeClient:
    def __init__(self, response=None, exc=None):
        self.orders = _FakeOrders(response, exc)


def _run_main(monkeypatch, capsys, client, slug="btc-15m"):
    monkeypatch.setattr(TOOL.poly, "_get_authenticated_client", lambda: client)
    rc = TOOL.main(slug)
    return rc, capsys.readouterr().out


def test_find_fees_collects_nested_dotted_paths_and_floats():
    found = TOOL._find_fees(
        {"a": {"fee": 0.07, "x": [{"fee": 1}]}, "fee2": "0.5"})
    assert found == [(".a.fee", 0.07), (".a.x[0].fee", 1.0)]


def test_find_fees_list_root_uses_index_path():
    assert TOOL._find_fees([1, {"fee": 2}]) == [("[1].fee", 2.0)]


def test_find_fees_ignores_non_numeric_and_empty():
    assert TOOL._find_fees({}) == []
    assert TOOL._find_fees(5) == []
    assert TOOL._find_fees("fee") == []
    assert TOOL._find_fees(None) == []
    # a string fee is not collected: the venue's JSON should carry a number,
    # and a silent skip here is why main prints "no fee field" rather than a
    # number (pinned, not fixed)
    assert TOOL._find_fees({"fee": "0.07"}) == []
    # bool is an int subclass: a boolean fee flag would be read as 1.0
    # (pinned as current behavior; reported in the completion note, not fixed)
    assert TOOL._find_fees({"fee": True}) == [(".fee", 1.0)]


def test_implied_theta_basic():
    assert TOOL._implied_theta(0.1, 100, 0.5) == pytest.approx(0.004)


def test_implied_theta_none_on_zero_or_negative_denominator():
    assert TOOL._implied_theta(1.0, 100, 1.0) is None
    assert TOOL._implied_theta(0.1, 100, 0.0) is None
    assert TOOL._implied_theta(0.1, 0, 0.5) is None
    assert TOOL._implied_theta(0.1, -5, 0.5) is None


def test_main_success_prints_model_venue_implied_and_diff(monkeypatch, capsys):
    client = _FakeClient(response={"fee": 0.5})
    # fake model fee = contracts * price, so each sample's expected line is
    # deterministic and proves main calls _taker_fee(contracts, price)
    monkeypatch.setattr(TOOL, "_taker_fee",
                        lambda contracts, price: contracts * price)
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 0
    assert "model=95.0000 venue=0.5" in out
    assert "model=50.0000 venue=0.5" in out
    assert "model=5.0000 venue=0.5" in out
    assert "diff=-94.5" in out       # 0.5 - 95.0
    assert "diff=-49.5" in out       # 0.5 - 50.0
    assert "diff=-4.5" in out        # 0.5 - 5.0
    assert "implied_Theta=" in out
    assert "NOTE: no network/preview data" not in out


def test_main_uses_the_real_taker_fee_model(monkeypatch, capsys):
    # the model line must come from the real _taker_fee, not a stub; venue
    # 1.74 is the rounded 0.0695 flat-schedule fee for 100 x 0.50
    client = _FakeClient(response={"fee": 1.74})
    rc, out = _run_main(monkeypatch, capsys, client)
    expected = TOOL._taker_fee(100, 0.5)
    assert rc == 0
    assert f"model={expected:.4f} venue=1.74" in out


def test_main_printed_theta_is_not_the_model_coefficient(monkeypatch, capsys):
    # known gap (reported, not fixed here - production edits out of scope):
    # main prints Theta from config.PM_TAKER_COEFFICIENT (default 0.095) but
    # _taker_fee uses the flat 0.0695 API schedule, so the printed Theta is
    # not the coefficient behind model=. Pinned so the mismatch stays visible
    # and fails if the owner fixes it.
    client = _FakeClient(response={"fee": 1.74})
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 0
    printed_theta = float(TOOL.config.PM_TAKER_COEFFICIENT)
    expected = TOOL._taker_fee(100, 0.5)
    implied = expected / (100 * 0.5 * 0.5)
    assert f"Theta={printed_theta}" in out
    assert f"model={expected:.4f}" in out
    assert abs(implied - printed_theta) > 0.01


def test_main_request_shape_and_sample_prices(monkeypatch, capsys):
    client = _FakeClient(response={"fee": 0.1})
    rc, _ = _run_main(monkeypatch, capsys, client, slug="btc-15m-test")
    assert rc == 0
    assert len(client.orders.calls) == 3
    for i, price in enumerate((0.95, 0.50, 0.05)):
        req = client.orders.calls[i]["request"]
        assert req["marketSlug"] == "btc-15m-test"
        assert req["intent"] == "ORDER_INTENT_BUY_LONG"
        assert req["type"] == "ORDER_TYPE_LIMIT"
        assert req["quantity"] == 100
        assert req["participateDontInitiate"] is False
        assert req["price"] == TOOL.poly._poly_amount(
            TOOL.poly._poly_price("yes", price))


def test_main_first_fee_in_traversal_order_wins(monkeypatch, capsys):
    client = _FakeClient(response={"meta": {"fee": 0.11},
                                  "order": {"fee": 0.22}})
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 0
    assert "venue=0.11" in out
    assert "venue=0.22" not in out


def test_main_prints_configured_theta_and_model_name(monkeypatch, capsys):
    monkeypatch.setattr(TOOL.config, "PM_TAKER_COEFFICIENT", 0.07)
    monkeypatch.setattr(TOOL.config, "PM_FEE_MODEL", "custom-model")
    rc, out = _run_main(monkeypatch, capsys, _FakeClient(response={"fee": 0.5}))
    assert rc == 0
    assert "PM_FEE_MODEL=custom-model Theta=0.07" in out


def test_main_preview_exception_returns_two_and_notes(monkeypatch, capsys):
    client = _FakeClient(exc=RuntimeError("boom"))
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 2
    assert "preview failed for yes 0.95 x100: boom" in out
    assert "diff=n/a" in out
    assert "implied_Theta=None" in out
    assert "NOTE: no network/preview data" in out


def test_main_no_fee_field_reports_keys_but_stays_zero(monkeypatch, capsys):
    # current behavior: a successful preview without a fee key is reported but
    # rc stays 0 (rc is only set to 2 on an exception) - a reporting gap,
    # pinned here rather than "fixed" in production
    client = _FakeClient(response={"ok": True})
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 0
    assert "preview OK but no fee field in response keys: ['ok']" in out
    assert "venue=None" in out
    assert "diff=n/a" in out
    assert "NOTE: no network/preview data" not in out


def test_main_client_constructor_failure_returns_two(monkeypatch, capsys):
    def boom():
        raise RuntimeError("no creds")
    monkeypatch.setattr(TOOL.poly, "_get_authenticated_client", boom)
    rc = TOOL.main("btc-15m")
    out = capsys.readouterr().out
    assert rc == 2
    assert "preview failed for yes 0.95 x100: no creds" in out


# --- GAP58-12 edge block: closes the gaps the original block left open ---
# Each expectation below was checked against scripts/fee_probe.py's actual
# code (2027-01-02): bool False is an int subclass and lands as 0.0;
# _implied_theta divides by contracts*price*(1-price) and returns None unless
# that denominator is > 0, so prices outside (0,1) are None; and a successful
# non-dict preview prints type(resp) with venue=None and diff=n/a while rc
# stays 0 (rc is only set on an exception).

def test_find_fees_boolean_false_is_collected_as_zero():
    # bool is an int subclass: False is a numeric fee value of 0.0 (pinned)
    assert TOOL._find_fees({"fee": False}) == [(".fee", 0.0)]


def test_implied_theta_zero_fee_is_zero_not_none():
    assert TOOL._implied_theta(0.0, 100, 0.5) == 0.0


def test_implied_theta_negative_fee_is_negative():
    assert TOOL._implied_theta(-0.1, 100, 0.5) == pytest.approx(-0.004)


@pytest.mark.parametrize("price", [1.5, -0.5])
def test_implied_theta_none_when_denominator_negative(price):
    # contracts * price * (1-price) < 0 outside (0, 1)
    assert TOOL._implied_theta(0.1, 100, price) is None


def test_main_non_dict_preview_reports_type_and_stays_zero(monkeypatch, capsys):
    # malformed input: a scalar preview body has no fee keys and must not crash
    client = _FakeClient(response="fee")
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 0
    assert "preview OK but no fee field in response keys: <class 'str'>" in out
    assert "venue=None" in out
    assert "diff=n/a" in out


def test_main_finds_fee_nested_in_list(monkeypatch, capsys):
    # the recursive collector reaches a fee inside a list, first-wins
    client = _FakeClient(response={"data": [{"fee": 0.3}]})
    rc, out = _run_main(monkeypatch, capsys, client)
    assert rc == 0
    assert "venue=0.3" in out