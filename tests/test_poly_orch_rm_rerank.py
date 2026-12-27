"""Tests for poly_us_trader._orch_rm_rerank_opportunities (shadow reward rerank).

Tests the helper directly with fake opp dicts: disabled / missing weights keep
base expiry order (fail-open), weights reorder by score with expiry tie-break,
no opp is dropped or added, and config defaults work when Omicron's ORCH_RM_*
keys are absent. No writes to /var/lib; no secrets.
"""
import sys
import types
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

sys.argv = ["poly_us_trader.py"]

import config  # noqa: E402
import poly_us_trader  # noqa: E402


@pytest.fixture(autouse=True)
def _setup_fake_scripts(monkeypatch):
    """Install fake scripts modules only for this test, restore afterward."""
    _fake_scripts = types.ModuleType("scripts")
    _fake_scripts.__path__ = []
    _fake_orm = types.ModuleType("scripts.orch_rm")
    _fake_scripts.orch_rm = _fake_orm
    monkeypatch.setitem(sys.modules, "scripts", _fake_scripts)
    monkeypatch.setitem(sys.modules, "scripts.orch_rm", _fake_orm)
    yield


def _build_opp(slug, price, cross_edge_cents, end_date=None, hours_left=None):
    opp = {"slug": slug, "price": price, "cross_edge_cents": cross_edge_cents}
    if end_date is not None:
        opp["end_date"] = end_date
    if hours_left is not None:
        opp["hours_left"] = hours_left
    return opp


def _base_key(opp):
    ed = opp.get("end_date") or ""
    if not ed:
        return float("inf")
    try:
        dt = datetime.fromisoformat(ed.replace("Z", "+00:00"))
        ts = dt.timestamp()
        if ts <= time.time():
            return float("inf")
        return ts
    except Exception:
        return float("inf")


def _install(monkeypatch, enabled=True, weights=None, load_raises=False, score_raises=False,
             set_path=True, set_max_age=True):
    if set_path:
        monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", str(Path("/tmp/opencode/fake_weights.json")))
    if set_max_age:
        monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_MAX_AGE_SECONDS", 3600.0)
    monkeypatch.setattr(config, "ORCH_RM_RERANK_ENABLED", enabled)

    def fake_load_reward_weights(path=None, max_age_seconds=3600.0):
        if load_raises:
            raise RuntimeError("loader down")
        return {} if weights is None else dict(weights)

    def fake_score_trade_features(features, weights):
        if score_raises:
            raise RuntimeError("scorer down")
        return features["claimed_edge_cents"] - features["entry_price_cents"] * 0.01

    # Access fake module via sys.modules (set up by _setup_fake_scripts fixture)
    fake_orm = sys.modules.get("scripts.orch_rm")
    if fake_orm is not None:
        fake_orm.load_reward_weights = fake_load_reward_weights
        fake_orm.score_trade_features = fake_score_trade_features


def _slugs(opps):
    return [o["slug"] for o in opps]


def test_rerank_disabled_keeps_base_order(monkeypatch):
    """ORCH_RM_RERANK_ENABLED=False -> base expiry order unchanged."""
    _install(monkeypatch, enabled=False)
    opps = [
        _build_opp("late", 0.95, 5.0, end_date="2099-12-28T00:00:00Z"),
        _build_opp("soon", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["soon", "late"]


def test_rerank_less_than_two_keeps_base_order(monkeypatch):
    """len(opps) < 2 -> unchanged (no rerank needed)."""
    _install(monkeypatch, enabled=True, weights={"w": 1.0})
    opps = [_build_opp("only", 0.95, 5.0, end_date="2099-12-28T00:00:00Z")]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert result == opps


def test_rerank_missing_weights_fail_open(monkeypatch):
    """weights == {} -> base order preserved (fail-open)."""
    _install(monkeypatch, enabled=True, weights={})
    opps = [
        _build_opp("late", 0.95, 5.0, end_date="2099-12-28T00:00:00Z"),
        _build_opp("soon", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["soon", "late"]


def test_rerank_loader_raises_fail_open(monkeypatch):
    """load_reward_weights raising -> base order preserved (fail-open)."""
    _install(monkeypatch, enabled=True, load_raises=True)
    opps = [
        _build_opp("late", 0.95, 5.0, end_date="2099-12-28T00:00:00Z"),
        _build_opp("soon", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["soon", "late"]


def test_rerank_scorer_raises_fail_open(monkeypatch):
    """score_trade_features raising -> opps sort last, base order preserved."""
    _install(monkeypatch, enabled=True, weights={"w": 1.0}, score_raises=True)
    opps = [
        _build_opp("soon", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
        _build_opp("late", 0.95, 5.0, end_date="2099-12-28T00:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["soon", "late"]


def test_rerank_reorders_by_score(monkeypatch):
    """Higher reward score sorts first even if expiry is later."""
    _install(monkeypatch, enabled=True, weights={"w": 1.0})
    # B: price .90 edge 5.0 -> score 4.10, later expiry
    # A: price .95 edge 5.0 -> score 4.05, sooner expiry
    opps = [
        _build_opp("A", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
        _build_opp("B", 0.90, 5.0, end_date="2099-12-28T00:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["B", "A"]


def test_rerank_tiebreak_by_expiry(monkeypatch):
    """Equal score -> tie-break by expiry soonest first."""
    _install(monkeypatch, enabled=True, weights={"w": 1.0})
    opps = [
        _build_opp("late", 0.95, 5.0, end_date="2099-12-28T00:00:00Z"),
        _build_opp("soon", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["soon", "late"]


def test_rerank_no_opps_dropped_added(monkeypatch):
    """Rerank preserves the exact set and identity of opps (no drop/add/modify)."""
    _install(monkeypatch, enabled=True, weights={"w": 1.0})
    opps = [
        _build_opp("one", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
        _build_opp("two", 0.90, 4.0, end_date="2099-12-27T02:00:00Z"),
        _build_opp("three", 0.85, 6.0, end_date="2099-12-27T03:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert len(result) == len(opps)
    assert {o["slug"] for o in result} == {o["slug"] for o in opps}
    by_slug = {o["slug"]: o for o in opps}
    for o in result:
        assert by_slug[o["slug"]] is o  # same object, not copied


def test_rerank_config_defaults_when_attrs_absent(monkeypatch):
    """No ORCH_RM_* attrs on config -> getattr defaults; rerank still works."""
    for attr in ("ORCH_RM_RERANK_ENABLED", "ORCH_RM_WEIGHTS_PATH",
                 "ORCH_RM_WEIGHTS_MAX_AGE_SECONDS"):
        monkeypatch.delattr(config, attr, raising=False)
    fake_orm = sys.modules.get("scripts.orch_rm")
    assert fake_orm is not None, "Fixture _setup_fake_scripts must be active"
    fake_orm.load_reward_weights = lambda path=None, max_age_seconds=3600.0: {"w": 1.0}
    fake_orm.score_trade_features = lambda features, weights: (
        features["claimed_edge_cents"] - features["entry_price_cents"] * 0.01)
    opps = [
        _build_opp("late", 0.95, 5.0, end_date="2099-12-28T00:00:00Z"),
        _build_opp("soon", 0.95, 5.0, end_date="2099-12-27T01:00:00Z"),
    ]
    result = poly_us_trader._orch_rm_rerank_opportunities(opps, _base_key)
    assert _slugs(result) == ["soon", "late"]
