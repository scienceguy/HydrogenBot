#!/usr/bin/env python3
"""GAP113-26: deep third-pass edge audit of decision.py (DRY, test-only).

Existing primary-surface coverage (not duplicated here):
  * tests/test_decision.py (18) - evaluate_kl_health none/watch/block/boundary
    clamping; evaluate_calibration None/below/at/above; make_decision gate
    block/shadow/fv-block/kl-block/cal-block/all-pass; should_trade wrapper;
    format_decision minimal allow/block.
  * tests/test_gap45_04_gap45_decision_record_gate_wiring.py (26) - gate result
    attach/hard-block/shadow, gates-disabled, fv EV fail/record/disabled, kl
    block/warn/none-both/disabled, cal fail/ok/none-fallback/skip,
    evaluate_calibration branches at 0.20, format_decision components (KL WARN)
    and no-secrets, should_trade wrap, reason prefixes, record determinism.
  * tests/test_gap107_09_gap107_decision_audit.py (10) - KL non-finite, cal
    nan/negative, threshold equality/ULP, KL out-of-range clamp, malformed
    market (TypeError mid_yes, empty coercion, ValueError strike), KL both-None.

NEW EDGES ONLY (each pins a behavior no prior pass asserts):

  S1  side=None inference with a VALID mid_yes: mid < 50 -> "no", mid >= 50
      -> "yes" (the <50 / >=50 boundary and the 0/100 extremes). Prior passes
      only hit side=None with malformed mid_yes (TypeError) or never assert
      the inferred side at all.
  S2  series fallback: market.series None or "" (falsy) -> fv_input.series is
      market.ticker; a present series wins over ticker.
  S3  evaluate_kl_health config-attribute deletion: when
      config.GATES_KL_WATCH_THRESHOLD / GATES_KL_BLOCK_THRESHOLD are absent,
      the getattr fallbacks 0.05 / 0.15 apply (a KL of ~0.075 warns but does
      not block; a huge KL still blocks). GAP107-09 sets the attrs, never
      deletes them.
  S4  evaluate_kl_health exception fallback: symmetric_kl_divergence raising
      ValueError / ZeroDivisionError returns (None, False, False) via the
      except clause - untested everywhere.
  S5  evaluate_calibration custom threshold parameter: 0.25@0.30 ok,
      0.35@0.30 not ok, 0.30@0.30 ok (<= boundary). Prior passes use 0.20.
  S6  format_decision edges: gate metrics missing 'decision' -> "n/a"; KL OK
      label (kl present, no warn/block); KL BLOCK label; fv price 0 ->
      "$0.00"; cal FAIL label; and a full four-part composition.
  S7  all four stages disabled simultaneously -> allow=True with reasons == [],
      gate_result/fair_value/kl_divergence None, calibration_ok default True,
      recommended_path "none". Prior passes disable one stage at a time.
  S8  DecisionResult/DecisionInput constructor defaults and reasons-list
      isolation (default_factory), incl. DecisionInput.brier_threshold ==
      0.20 default.
  S9  DecisionInput.brier_threshold is NOT read by make_decision: with
      brier_threshold=0.01 but brier 0.19 and config threshold 0.20, the
      decision still allows (the dataclass field is a dead knob; config
      governs). Pinned as observed behavior, not as a recommended change.
  S10  late block retains the fair-value recommendation: fv passes (maker@90)
      then KL blocks -> allow False but recommended_path/price/ev still hold
      the fv values (allow is authoritative; the recommendation is not
      cleared). Prior passes assert the block, not the retained fields.
  S11  KL wiring skips when only ONE mid is None: with
      kalshi_mid=None / polymarket_mid set and GATES_KL_ENABLED, evaluate_kl
      _health is not called at all (patched to raise if called) and
      kl_divergence stays None. gap45_04 covers both-None only.

No strict xfails: every pinned edge is a real, observable behavior of the
current code (some S9/S10 are warts, documented as-is, not recommended for
change). Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""
import math
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

import config
import decision
import fair_value
import gates


def _market(**over) -> SimpleNamespace:
    base = SimpleNamespace(
        ticker="KXBTC15M-TEST", strike=95000.0, minutes_left=8.0,
        series="KXBTC15M", mid_yes=95,
    )
    base.__dict__.update(over)
    return base


def _fv_result(path="maker", price=90, ev=0.01) -> fair_value.FairValueResult:
    return fair_value.FairValueResult(
        p_hat=0.6, p_hat_lower=0.55, p_hat_upper=0.65,
        maker_entry_price_cents=price, maker_fill_prob=0.5, maker_fee=0.0,
        maker_ev=ev, maker_net_ev=ev,
        taker_entry_price_cents=price, taker_fee=0.0, taker_ev=ev,
        taker_net_ev=ev,
        recommended_path=path, recommended_entry_price=price, recommended_ev=ev,
    )


def _run_fv(monkeypatch, market, side=None, spot_state=None, captured=None,
            fv=None):
    """Run make_decision with gates/KL/cal off and fair value stubbed."""
    monkeypatch.setattr(config, "GATES_ENABLED", False)
    monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", True)
    monkeypatch.setattr(config, "FAIR_VALUE_MIN_EV", 0.001)
    monkeypatch.setattr(config, "GATES_KL_ENABLED", False)
    monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", False)
    fv = fv or _fv_result()

    def fake_fv(inp):
        if captured is not None:
            captured.append(inp)
        return fv

    with patch("decision.fair_value.compute_fair_value", side_effect=fake_fv):
        return decision.make_decision(
            decision.DecisionInput(market=market, spot_state=spot_state, side=side)
        )


def _run_all_but_kl_blocking(monkeypatch, kl_result):
    """Gates/fv on-and-passing, KL forced to kl_result, cal off."""
    monkeypatch.setattr(config, "GATES_ENABLED", False)
    monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", True)
    monkeypatch.setattr(config, "FAIR_VALUE_MIN_EV", 0.001)
    monkeypatch.setattr(config, "GATES_KL_ENABLED", True)
    monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", False)
    monkeypatch.setattr(decision.fair_value, "compute_fair_value",
                        lambda _i: _fv_result("maker", 90, 0.01))
    monkeypatch.setattr(decision, "evaluate_kl_health",
                        lambda a, b: kl_result)
    return decision.make_decision(
        decision.DecisionInput(
            market=_market(), side="yes",
            spot_state={"spot": 100000.0, "sigma_per_min": 0.001},
            kalshi_mid=95.0, polymarket_mid=50.0,
        )
    )


# ---------------------------------------------------------------------------
# S1 - side inference with a valid mid_yes
# ---------------------------------------------------------------------------

class TestSideInference:
    def test_below_50_is_no(self, monkeypatch):
        captured = []
        r = _run_fv(monkeypatch, _market(mid_yes=49), side=None, captured=captured)
        assert r.allow is True
        assert captured[0].side == "no"

    def test_boundary_50_is_yes(self, monkeypatch):
        captured = []
        _run_fv(monkeypatch, _market(mid_yes=50), side=None, captured=captured)
        assert captured[0].side == "yes"

    @pytest.mark.parametrize("mid,want", [
        (0, "no"), (100, "yes"), (49.999, "no"), (50.001, "yes"),
    ])
    def test_extremes_and_around_boundary(self, monkeypatch, mid, want):
        captured = []
        _run_fv(monkeypatch, _market(mid_yes=mid), side=None, captured=captured)
        assert captured[0].side == want

    def test_should_trade_forwards_inferred_side(self, monkeypatch):
        captured = []
        monkeypatch.setattr(config, "GATES_ENABLED", False)
        monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", True)
        monkeypatch.setattr(config, "FAIR_VALUE_MIN_EV", 0.001)
        monkeypatch.setattr(config, "GATES_KL_ENABLED", False)
        monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", False)

        def fake_fv(inp):
            captured.append(inp)
            return _fv_result()

        with patch("decision.fair_value.compute_fair_value",
                   side_effect=fake_fv):
            r = decision.should_trade(_market(mid_yes=49), side=None)
        assert r.allow is True
        assert captured[0].side == "no"


# ---------------------------------------------------------------------------
# S2 - series falls back to ticker when series is None/empty
# ---------------------------------------------------------------------------

class TestSeriesFallback:
    def test_none_series_uses_ticker(self, monkeypatch):
        captured = []
        _run_fv(monkeypatch, _market(series=None,
                                     ticker="KXBTC15M-FALLBACK"),
                side="yes", captured=captured)
        assert captured[0].series == "KXBTC15M-FALLBACK"

    def test_empty_series_uses_ticker(self, monkeypatch):
        captured = []
        _run_fv(monkeypatch, _market(series="", ticker="KXBTC15M-EMPTY"),
                side="yes", captured=captured)
        assert captured[0].series == "KXBTC15M-EMPTY"

    def test_present_series_wins(self, monkeypatch):
        captured = []
        _run_fv(monkeypatch, _market(series="KXBTC15M", ticker="OTHER"),
                side="yes", captured=captured)
        assert captured[0].series == "KXBTC15M"


# ---------------------------------------------------------------------------
# S3 - KL threshold config-attribute deletion -> getattr defaults 0.05/0.15
# ---------------------------------------------------------------------------

class TestKlThresholdConfigDefaults:
    def test_deleted_attrs_use_default_thresholds(self, monkeypatch):
        monkeypatch.delattr(config, "GATES_KL_WATCH_THRESHOLD", raising=False)
        monkeypatch.delattr(config, "GATES_KL_BLOCK_THRESHOLD", raising=False)
        # ~0.075: above the default 0.05 watch, below the default 0.15 block.
        kl, warn, block = decision.evaluate_kl_health(45.0, 65.0)
        assert kl is not None and math.isfinite(kl)
        assert 0.05 < kl < 0.15
        assert warn is True and block is False
        # huge KL still blocks under the default 0.15
        kl2, warn2, block2 = decision.evaluate_kl_health(95.0, 50.0)
        assert block2 is True and warn2 is True


# ---------------------------------------------------------------------------
# S4 - symmetric_kl_divergence exception fallback
# ---------------------------------------------------------------------------

class TestKlHealthExceptionFallback:
    @pytest.mark.parametrize("exc", [ValueError, ZeroDivisionError])
    def test_raiser_returns_none_no_warn_no_block(self, monkeypatch, exc):
        def boom(*a, **k):
            raise exc("boom")

        monkeypatch.setattr(decision, "symmetric_kl_divergence", boom)
        kl, warn, block = decision.evaluate_kl_health(95.0, 90.0)
        assert kl is None and warn is False and block is False


# ---------------------------------------------------------------------------
# S5 - evaluate_calibration custom threshold
# ---------------------------------------------------------------------------

class TestCalibrationCustomThreshold:
    def test_above_default_threshold_below_custom_ok(self):
        ok, reason = decision.evaluate_calibration(0.25, 0.30)
        assert ok is True and "<=" in reason

    def test_above_custom_threshold_not_ok(self):
        ok, reason = decision.evaluate_calibration(0.35, 0.30)
        assert ok is False and "miscalibrated" in reason

    def test_at_custom_threshold_ok(self):
        ok, _ = decision.evaluate_calibration(0.30, 0.30)
        assert ok is True  # strict '>' blocks, equality passes


# ---------------------------------------------------------------------------
# S6 - format_decision edges
# ---------------------------------------------------------------------------

class TestFormatDecisionEdges:
    def _result(self, **over) -> decision.DecisionResult:
        base = decision.DecisionResult(
            allow=True, reasons=["x"],
            gate_result=gates.GateResult(allowed=True, reasons=[], metrics={}),
            fair_value=_fv_result("maker", 0, 0.01),  # price 0 -> "$0.00"
            kl_divergence=0.01, kl_warning=False, kl_block=False,
            calibration_ok=False,
            calibration_reason="Brier 0.30 > 0.20 (miscalibrated)",
        )
        base.__dict__.update(over)
        return base

    def test_gate_metrics_missing_decision_is_na(self):
        out = decision.format_decision(self._result())
        assert "gate=n/a" in out

    def test_kl_ok_label(self):
        out = decision.format_decision(self._result())
        assert "KL=0.0100 OK" in out
        assert "WARN" not in out and "BLOCK" not in out.split("KL=")[1].split("|")[0]

    def test_kl_block_label(self):
        out = decision.format_decision(
            self._result(kl_divergence=0.50, kl_warning=False, kl_block=True))
        assert "KL=0.5000 BLOCK" in out

    def test_kl_warn_label(self):
        out = decision.format_decision(
            self._result(kl_divergence=0.10, kl_warning=True, kl_block=False))
        assert "KL=0.1000 WARN" in out

    def test_fv_zero_price_dollars(self):
        out = decision.format_decision(self._result())
        assert "fv=maker@$0.00 EV=$0.0100" in out

    def test_cal_fail_label(self):
        out = decision.format_decision(self._result())
        assert "cal=FAIL" in out

    def test_full_composition_all_labels(self):
        out = decision.format_decision(self._result(
            gate_result=gates.GateResult(allowed=True, reasons=[],
                                         metrics={"decision": "ALLOW"}),
            fair_value=_fv_result("maker", 90, 0.01),
            kl_divergence=0.10, kl_warning=True, kl_block=False,
            calibration_ok=True, calibration_reason="Brier 0.10 <= 0.20 (calibrated)",
        ))
        assert "DECISION ALLOW" in out
        assert "gate=ALLOW" in out
        assert "fv=maker@$0.90 EV=$0.0100" in out
        assert "KL=0.1000 WARN" in out
        assert "cal=OK" in out


# ---------------------------------------------------------------------------
# S7 - all four stages disabled
# ---------------------------------------------------------------------------

class TestAllStagesDisabled:
    def test_all_disabled_allows_with_empty_reasons(self, monkeypatch):
        monkeypatch.setattr(config, "GATES_ENABLED", False)
        monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", False)
        monkeypatch.setattr(config, "GATES_KL_ENABLED", False)
        monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", False)
        r = decision.make_decision(
            decision.DecisionInput(market=_market(), side="yes"))
        assert r.allow is True
        assert r.reasons == []
        assert r.gate_result is None
        assert r.fair_value is None
        assert r.kl_divergence is None
        assert r.kl_warning is False and r.kl_block is False
        assert r.calibration_ok is True  # untouched default
        assert r.calibration_reason == ""
        assert r.recommended_path == "none"
        assert r.recommended_price == 0 and r.recommended_ev == 0.0


# ---------------------------------------------------------------------------
# S8 - dataclass constructor defaults and reasons-list isolation
# ---------------------------------------------------------------------------

class TestDataclassDefaults:
    def test_decision_result_defaults_and_isolation(self):
        r1 = decision.DecisionResult(allow=False)
        r2 = decision.DecisionResult(allow=False)
        assert r1.allow is False
        assert r1.reasons == [] and r1.reasons is not r2.reasons
        r1.reasons.append("x")
        assert r2.reasons == []  # no shared mutable default
        assert r1.gate_result is None and r1.fair_value is None
        assert r1.kl_divergence is None
        assert r1.kl_warning is False and r1.kl_block is False
        assert r1.calibration_ok is True and r1.calibration_reason == ""
        assert r1.recommended_path == "none"
        assert r1.recommended_price == 0 and r1.recommended_ev == 0.0

    def test_decision_input_defaults(self):
        d = decision.DecisionInput(market=_market())
        assert d.brier_threshold == 0.20
        assert d.spot_state is None and d.orderbook is None and d.side is None
        assert d.entry_price_cents is None
        assert d.yes_bid is None and d.yes_ask is None
        assert d.no_bid is None and d.no_ask is None
        assert d.ml_prob_up is None
        assert d.kalshi_mid is None and d.polymarket_mid is None
        assert d.brier_score is None


# ---------------------------------------------------------------------------
# S9 - DecisionInput.brier_threshold is a dead knob (config governs)
# ---------------------------------------------------------------------------

class TestBrierThresholdFieldUnused:
    def test_field_ignored_config_threshold_governs(self, monkeypatch):
        monkeypatch.setattr(config, "GATES_ENABLED", False)
        monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", True)
        monkeypatch.setattr(config, "FAIR_VALUE_MIN_EV", 0.001)
        monkeypatch.setattr(config, "GATES_KL_ENABLED", False)
        monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", True)
        monkeypatch.setattr(config, "CALIBRATION_BRIER_THRESHOLD", 0.20)
        monkeypatch.setattr(decision.fair_value, "compute_fair_value",
                            lambda _i: _fv_result())
        r = decision.make_decision(
            decision.DecisionInput(market=_market(), side="yes",
                                   brier_score=0.19, brier_threshold=0.01))
        # 0.19 <= config 0.20 -> OK; the 0.01 field is not read.
        assert r.calibration_ok is True
        assert r.allow is True


# ---------------------------------------------------------------------------
# S10 - late KL block retains the fair-value recommendation
# ---------------------------------------------------------------------------

class TestLateBlockRetainsRecommendation:
    def test_kl_block_after_fv_keeps_recommendation(self, monkeypatch):
        r = _run_all_but_kl_blocking(monkeypatch, (0.50, False, True))
        assert r.allow is False
        assert r.kl_block is True
        assert r.kl_divergence == 0.50
        # recommendation populated before the KL block is not cleared
        assert r.recommended_path == "maker"
        assert r.recommended_price == 90
        assert r.recommended_ev == 0.01
        assert any("kl: divergence" in x for x in r.reasons)

    def test_kl_warn_after_fv_keeps_recommendation_and_allows(self, monkeypatch):
        r = _run_all_but_kl_blocking(monkeypatch, (0.10, True, False))
        assert r.allow is True
        assert r.kl_warning is True and r.kl_block is False
        assert r.recommended_path == "maker"
        assert r.recommended_price == 90


# ---------------------------------------------------------------------------
# S11 - KL wiring skips with only one mid None
# ---------------------------------------------------------------------------

class TestKlOneSidedNoneSkippedAtWiring:
    def test_one_sided_none_does_not_call_kl_health(self, monkeypatch):
        monkeypatch.setattr(config, "GATES_ENABLED", False)
        monkeypatch.setattr(config, "FAIR_VALUE_ENABLED", True)
        monkeypatch.setattr(config, "FAIR_VALUE_MIN_EV", 0.001)
        monkeypatch.setattr(config, "GATES_KL_ENABLED", True)
        monkeypatch.setattr(config, "CALIBRATION_BREAKER_ENABLED", False)
        monkeypatch.setattr(decision.fair_value, "compute_fair_value",
                            lambda _i: _fv_result())

        def raiser(a, b):
            raise AssertionError(
                "evaluate_kl_health must not be called with one None mid")

        monkeypatch.setattr(decision, "evaluate_kl_health", raiser)
        r = decision.make_decision(
            decision.DecisionInput(
                market=_market(), side="yes",
                spot_state={"spot": 100000.0, "sigma_per_min": 0.001},
                kalshi_mid=None, polymarket_mid=95.0,
            )
        )
        assert r.kl_divergence is None
        assert r.kl_warning is False and r.kl_block is False
        assert r.allow is True